package service

import (
	"bytes"
	"cmp"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/asyncsettle"
	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edge"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheEdgePassesTheEnclavesCallsToPythonWithItsVerdict: a process with
// the edge configured serves it beside the node, reading the enclave's
// boot from the entity table and passing the call to Python (a test
// server here) with the verdict on the boot's signature; Python's answer
// comes back as it was.
func TestTheEdgePassesTheEnclavesCallsToPythonWithItsVerdict(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	kid := storetest.UniqueID("boot")
	body := `{"kid":"` + kid + `","jwk":{"kty":"OKP","crv":"Ed25519","x":"` + base64.RawURLEncoding.EncodeToString(public) +
		`"},"approved":true,"verified":true,"image_digest":"sha256:abc","attestation_kind":"gcp-cs-jwt","registered_at":"2026-10-19T00:00:00Z"}`
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Insert("tr_entities", []string{"kind", "id", "body", "updated_at"},
		[]any{"spend_lease_boot", kid, body, spanner.CommitTimestamp})}); err != nil {
		t.Fatal(err)
	}
	type seen struct{ verdict, path, body, token string }
	saw := make(chan seen, 4)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		saw <- seen{verdict: r.Header.Get(edge.VerdictHeader), path: r.URL.Path, body: string(b), token: r.Header.Get(edge.TokenHeader)}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":{"code":402}}`))
	}))
	defer python.Close()

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	edgeLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cfg := config(ln)
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: python.URL, Token: "token-1"}
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})

	request := `{"api_key_lookup_hash":"lookup-1","model":"m"}`
	sig := ed25519.Sign(private, edge.Digest(http.MethodPost, "/internal/gateway/authorize", []byte(request)))
	client := &http.Client{Timeout: 10 * time.Second}
	var resp *http.Response
	eventually(t, 20*time.Second, "the edge serving", func() (bool, error) {
		req, _ := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/authorize", strings.NewReader(request))
		req.Header.Set(edge.TokenHeader, "token-1")
		req.Header.Set(edge.BootHeader, "kid="+kid+",sig="+base64.RawURLEncoding.EncodeToString(sig))
		var err error
		resp, err = client.Do(req)
		return err == nil, nil
	})
	defer resp.Body.Close()
	answer, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusPaymentRequired || string(answer) != `{"error":{"code":402}}` {
		t.Fatalf("python's answer: %d %s", resp.StatusCode, answer)
	}
	got := <-saw
	if got.verdict != string(edge.Verified) || got.path != "/internal/gateway/authorize" || got.body != request || got.token != "token-1" {
		t.Fatalf("python saw %+v", got)
	}

	// An unknown boot and an altered signature are Invalid: the verdict
	// came from the store's boot and the signature over these bytes.
	for name, header := range map[string]string{
		"unknown boot":      "kid=boot-none,sig=" + base64.RawURLEncoding.EncodeToString(sig),
		"altered signature": "kid=" + kid + ",sig=" + base64.RawURLEncoding.EncodeToString(append([]byte{sig[0] ^ 1}, sig[1:]...)),
	} {
		req, _ := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/authorize", strings.NewReader(request))
		req.Header.Set(edge.TokenHeader, "token-1")
		req.Header.Set(edge.BootHeader, header)
		r, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if got := <-saw; got.verdict != string(edge.Invalid) {
			t.Fatalf("%s: verdict %q", name, got.verdict)
		}
	}
	// The membership row names the edge.
	eventually(t, 10*time.Second, "the membership row", func() (bool, error) {
		row, err := shared.Single().ReadRow(ctx, "tr_fastpath_member", spanner.Key{ln.Addr().String()}, []string{"roles"})
		if err != nil {
			return false, err
		}
		var roles []string
		if err := row.Column(0, &roles); err != nil {
			return false, err
		}
		return strings.Join(roles, ",") == "owner,frontdoor,auditor,edge", nil
	})

	// The node's own front door still serves beside it, on its own port.
	health, err := client.Post("http://"+ln.Addr().String()+"/v1/authorize", "application/json", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	health.Body.Close()
	if health.StatusCode == http.StatusNotFound {
		t.Fatal("the front door is gone")
	}
}

// TestTheEdgesHealthLeavesBeforeTheProcessStops: both Run's context and
// Leave turn the balancer away while the node's leaving write is under way.
func TestTheEdgesHealthLeavesBeforeTheProcessStops(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, signal := range []string{"context", "Leave"} {
		t.Run(signal, func(t *testing.T) {
			entered, release := make(chan struct{}), make(chan struct{})
			unblock := sync.OnceFunc(func() { close(release) })
			var once sync.Once
			unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
				opts ...grpc.CallOption) error {
				if q, ok := req.(*spannerpb.ExecuteSqlRequest); ok && tagOf(q) == "fastpath-heartbeat" &&
					q.GetParams().GetFields()["state"].GetStringValue() == store.Leaving {
					once.Do(func() { close(entered) })
					select {
					case <-release:
					case <-ctx.Done():
						return ctx.Err()
					}
				}
				return invoker(ctx, method, req, reply, cc, opts...)
			}
			db, err := emulator.Client(context.Background(), "spike",
				option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(db.Close)
			ln, edgeLn := listen(t), listen(t)
			leave := make(chan struct{})
			cfg := config(ln)
			cfg.Auditor, cfg.Leave, cfg.Store.LiveFor = false, leave, 10*time.Second
			cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn,
				Upstream: "http://python.invalid", Token: "token-1"}
			clients := Clients{Spanner: db, PubSub: pubSub(t)}
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan struct{})
			var runErr error
			go func() {
				runErr = Run(ctx, cfg, clients)
				close(done)
			}()
			t.Cleanup(func() {
				unblock()
				cancel()
				select {
				case <-done:
					if runErr != nil {
						t.Errorf("the process ended: %v", runErr)
					}
				case <-time.After(20 * time.Second):
					t.Error("the process did not stop")
				}
			})
			client := &http.Client{Timeout: 5 * time.Second}
			eventually(t, 20*time.Second, "the node serving", func() (bool, error) {
				resp, err := client.Get("http://" + ln.Addr().String() + "/owner/ping")
				if err != nil {
					return false, nil
				}
				resp.Body.Close()
				return resp.StatusCode == http.StatusNoContent, nil
			})
			health := func(code int, body string) {
				t.Helper()
				resp, err := client.Get("http://" + edgeLn.Addr().String() + "/internal/gateway/edge/health")
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				answer, _ := io.ReadAll(resp.Body)
				if resp.StatusCode != code || string(answer) != body {
					t.Fatalf("health: %d %q", resp.StatusCode, answer)
				}
			}
			health(http.StatusOK, `{"status":"serving"}`)
			if signal == "context" {
				cancel()
			} else {
				close(leave)
			}
			select {
			case <-entered:
			case <-done:
				t.Fatalf("the process stopped before leaving: %v", runErr)
			case <-time.After(10 * time.Second):
				t.Fatal("the node did not begin leaving")
			}
			health(http.StatusServiceUnavailable, `{"status":"leaving"}`)
			select {
			case <-done:
				t.Fatalf("the process stopped before its leaving write ended: %v", runErr)
			default:
			}
			unblock()
		})
	}
}

func TestAnEdgeNeedsItsUpstreamAndToken(t *testing.T) {
	cfg := Defaults()
	cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.Edge = EdgeConfig{Address: "127.0.0.1:2"}
	if err := cfg.valid(); err == nil || !strings.Contains(err.Error(), "edge") {
		t.Fatalf("an edge without its upstream and token: %v", err)
	}
	cfg.Edge.Upstream, cfg.Edge.Token = "http://python.internal", "t"
	if err := cfg.valid(); err != nil {
		t.Fatalf("a whole edge: %v", err)
	}
	// An edge leaves with the admission node; a member without one would
	// answer the balancer serving for ever.
	cfg.Admission, cfg.Auditor = false, true
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor", "projects/spike/subscriptions/stager"
	if err := cfg.valid(); err == nil || !strings.Contains(err.Error(), "admission node") {
		t.Fatalf("an edge without an admission node: %v", err)
	}
}

// TestAProcessWithTheSnapshotPollsItBesideTheEdge: configured, the edge's
// routing snapshot and edge policy are polled from the upstream with the
// internal token by the running process, and authorizes still get Python's
// answer as it was.
func TestAProcessWithTheSnapshotPollsItBesideTheEdge(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	polls := make(chan string, 16)
	policyPolls := make(chan string, 16)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/edge-policy" {
			select {
			case policyPolls <- r.Header.Get(edge.TokenHeader):
			default:
			}
			w.Header().Set("Retry-After", "2")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"status":"compiling","retry_at":0}`))
			return
		}
		if r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/routing-snapshot" {
			select {
			case polls <- r.Header.Get(edge.TokenHeader):
			default:
			}
			w.Header().Set("Retry-After", "1")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"status":"snapshot-refused","retry_at":0}`))
			return
		}
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":{"code":402}}`))
	}))
	defer python.Close()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	edgeLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	public, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	cfg := config(ln)
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: python.URL, Token: "token-1",
		SnapshotURL: python.URL + "/internal/fastpath/routing-snapshot", SnapshotKid: "routing-snapshot-1",
		SnapshotPublicKey: base64.RawURLEncoding.EncodeToString(public), SnapshotPlane: "gcp/us-central1", Shadow: true,
		PolicyURL: python.URL + "/internal/fastpath/edge-policy",
		BootWait:  1500 * time.Millisecond, BootAttempt: 250 * time.Millisecond}
	// The edge is built with the process's boot settings.
	built := make(chan edge.Config, 1)
	oldNew := newEdge
	t.Cleanup(func() { newEdge = oldNew })
	newEdge = func(c edge.Config) (*edge.Edge, error) {
		built <- c
		return oldNew(c)
	}
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	for what, ch := range map[string]chan string{"routing snapshot": polls, "edge policy": policyPolls} {
		select {
		case got := <-ch:
			if got != "token-1" {
				t.Fatalf("the %s poll carried %q, not the internal token", what, got)
			}
		case <-time.After(20 * time.Second):
			t.Fatalf("the process did not poll the %s", what)
		}
	}
	client := &http.Client{Timeout: 10 * time.Second}
	var resp *http.Response
	eventually(t, 20*time.Second, "the edge serving", func() (bool, error) {
		req, _ := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/authorize",
			strings.NewReader(`{"model":"m"}`))
		req.Header.Set(edge.TokenHeader, "token-1")
		var err error
		resp, err = client.Do(req)
		return err == nil, nil
	})
	defer resp.Body.Close()
	if answer, _ := io.ReadAll(resp.Body); resp.StatusCode != http.StatusPaymentRequired || string(answer) != `{"error":{"code":402}}` {
		t.Fatalf("python's answer: %d %s", resp.StatusCode, answer)
	}
	// The edge serves, so it was built.
	c := <-built
	if c.BootWait != 1500*time.Millisecond || c.BootAttempt != 250*time.Millisecond {
		t.Fatalf("the edge's boot wait %v and first try %v, want 1.5s and 250ms", c.BootWait, c.BootAttempt)
	}
}

// TestTheEdgesSnapshotGoesWithTheEdgeAndItsKey: the routing snapshot is the
// edge's, needs its key, kid and plane, and the shadow needs the snapshot;
// with no URL the edge polls nothing, which is the default.
func TestTheEdgesSnapshotGoesWithTheEdgeAndItsKey(t *testing.T) {
	cfg := Defaults()
	cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	if cfg.Edge.SnapshotURL != "" || cfg.Edge.Shadow {
		t.Fatalf("the defaults poll or compare: %+v", cfg.Edge)
	}
	public := base64.RawURLEncoding.EncodeToString(make([]byte, ed25519.PublicKeySize))
	whole := EdgeConfig{Address: "127.0.0.1:2", Upstream: "http://python.internal", Token: "t",
		SnapshotURL: "http://python.internal/internal/fastpath/routing-snapshot", SnapshotPublicKey: public,
		SnapshotKid: "routing-snapshot-1", SnapshotPlane: "gcp/us-central1", Shadow: true}
	cfg.Edge = whole
	if err := cfg.valid(); err != nil {
		t.Fatalf("a whole snapshot: %v", err)
	}
	snapshot, err := snapshotConfig(whole)
	if err != nil || snapshot.URL == nil || len(snapshot.Keys) != 1 || len(snapshot.Keys[0].PublicKey) != ed25519.PublicKeySize ||
		!snapshot.Shadow || snapshot.Keys[0].Kid != "routing-snapshot-1" || snapshot.Plane != "gcp/us-central1" {
		t.Fatalf("the snapshot's configuration: %+v %v", snapshot, err)
	}
	// A rotation's two keys, paired with their kids in order.
	rotation := whole
	rotation.SnapshotPublicKey = public + "," + base64.RawURLEncoding.EncodeToString(append(make([]byte, 31), 1))
	rotation.SnapshotKid = "routing-snapshot-1,routing-snapshot-2"
	if both, err := snapshotConfig(rotation); err != nil || len(both.Keys) != 2 || both.Keys[1].Kid != "routing-snapshot-2" ||
		both.Keys[1].PublicKey[31] != 1 {
		t.Fatalf("a rotation's keys: %+v %v", both, err)
	}
	if none, err := snapshotConfig(EdgeConfig{}); err != nil || none.URL != nil || none.Shadow {
		t.Fatalf("no URL polls nothing: %+v %v", none, err)
	}
	for _, c := range []struct {
		name   string
		change func(*EdgeConfig)
	}{
		{"no edge", func(e *EdgeConfig) { e.Address, e.Upstream, e.Token = "", "", "" }},
		{"a shadow with no snapshot", func(e *EdgeConfig) { e.SnapshotURL = "" }},
		{"no key", func(e *EdgeConfig) { e.SnapshotPublicKey = "" }},
		{"no kid", func(e *EdgeConfig) { e.SnapshotKid = "" }},
		{"no plane", func(e *EdgeConfig) { e.SnapshotPlane = "" }},
	} {
		cfg.Edge = whole
		c.change(&cfg.Edge)
		if err := cfg.valid(); err == nil {
			t.Errorf("%s: valid", c.name)
		}
	}
	for _, c := range []struct {
		name   string
		change func(*EdgeConfig)
	}{
		{"a short key", func(e *EdgeConfig) { e.SnapshotPublicKey = public[:20] }},
		{"a padded key", func(e *EdgeConfig) { e.SnapshotPublicKey = public + "=" }},
		{"another scheme", func(e *EdgeConfig) { e.SnapshotURL = "ftp://python.internal/x" }},
		{"a key without its kid", func(e *EdgeConfig) { e.SnapshotPublicKey = public + "," + public }},
	} {
		edgeCfg := whole
		c.change(&edgeCfg)
		if _, err := snapshotConfig(edgeCfg); err == nil {
			t.Errorf("%s: accepted", c.name)
		}
	}
}

// TestTheEdgesPolicyGoesWithTheEdgeAndTheSnapshotsKey: the edge policy is
// the edge's, and is verified with the routing snapshot's key, kid and
// plane (with or without the snapshot polled); with no URL, the default,
// the edge polls none.
func TestTheEdgesPolicyGoesWithTheEdgeAndTheSnapshotsKey(t *testing.T) {
	cfg := Defaults()
	cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	if cfg.Edge.PolicyURL != "" {
		t.Fatalf("the defaults poll the policy: %+v", cfg.Edge)
	}
	public := base64.RawURLEncoding.EncodeToString(make([]byte, ed25519.PublicKeySize))
	whole := EdgeConfig{Address: "127.0.0.1:2", Upstream: "http://python.internal", Token: "t",
		PolicyURL: "http://python.internal/internal/fastpath/edge-policy", SnapshotPublicKey: public,
		SnapshotKid: "routing-snapshot-1", SnapshotPlane: "gcp/us-central1"}
	cfg.Edge = whole
	if err := cfg.valid(); err != nil {
		t.Fatalf("a whole policy without the snapshot: %v", err)
	}
	policy, err := policyConfig(whole)
	if err != nil || policy.URL == nil || policy.URL.Path != "/internal/fastpath/edge-policy" || len(policy.Keys) != 1 ||
		policy.Keys[0].Kid != "routing-snapshot-1" || policy.Plane != "gcp/us-central1" {
		t.Fatalf("the policy's configuration: %+v %v", policy, err)
	}
	if snapshot, err := snapshotConfig(whole); err != nil || snapshot.URL != nil {
		t.Fatalf("the policy alone polls a snapshot: %+v %v", snapshot, err)
	}
	if none, err := policyConfig(EdgeConfig{SnapshotURL: "http://python.internal/x", SnapshotPublicKey: public,
		SnapshotKid: "k", SnapshotPlane: "gcp/us-central1"}); err != nil || none.URL != nil {
		t.Fatalf("no URL polls nothing: %+v %v", none, err)
	}
	for _, c := range []struct {
		name   string
		change func(*EdgeConfig)
	}{
		{"no edge", func(e *EdgeConfig) { e.Address, e.Upstream, e.Token = "", "", "" }},
		{"no key", func(e *EdgeConfig) { e.SnapshotPublicKey = "" }},
		{"no kid", func(e *EdgeConfig) { e.SnapshotKid = "" }},
		{"no plane", func(e *EdgeConfig) { e.SnapshotPlane = "" }},
	} {
		cfg.Edge = whole
		c.change(&cfg.Edge)
		if err := cfg.valid(); err == nil {
			t.Errorf("%s: valid", c.name)
		}
	}
	for name, change := range map[string]func(*EdgeConfig){
		"another scheme": func(e *EdgeConfig) { e.PolicyURL = "ftp://python.internal/x" },
		"no host":        func(e *EdgeConfig) { e.PolicyURL = "http:///internal/fastpath/edge-policy" },
		"a short key":    func(e *EdgeConfig) { e.SnapshotPublicKey = public[:20] },
	} {
		edgeCfg := whole
		change(&edgeCfg)
		if _, err := policyConfig(edgeCfg); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// TestAFailedProcessIsNotServing: a part's failure ends the parts without
// their leaving, so the edge's answer follows the parts' context too.
func TestAFailedProcessIsNotServing(t *testing.T) {
	p := &parts{caller: context.Background(), armed: make(chan struct{})}
	p.ctx, p.cancel = context.WithCancel(context.Background())
	defer p.cancel()
	if !p.serving() {
		t.Fatal("a running process is serving")
	}
	p.fail(errors.New("a part failed"))
	if p.serving() {
		t.Fatal("a failed process still serving")
	}
	q := &parts{caller: context.Background(), armed: make(chan struct{})}
	q.ctx, q.cancel = context.WithCancel(context.Background())
	defer q.cancel()
	q.retiring.Store(true)
	if q.serving() {
		t.Fatal("a retiring process still serving")
	}
}

// forget removes the ring row an earlier test's node left at ln's address: the
// tests share a database, and the system hands out a closed port again.
func forget(t *testing.T, ln net.Listener) {
	t.Helper()
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{
		spanner.Delete("tr_fastpath_member", spanner.Key{ln.Addr().String()})}); err != nil {
		t.Fatal(err)
	}
}

// TestAnEdgeUpstreamIsAnHTTPURL: a scheme the edge cannot speak fails the
// process before any row is taken, as a taken port does.
func TestAnEdgeUpstreamIsAnHTTPURL(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	forget(t, ln)
	cfg := config(ln)
	cfg.Edge = EdgeConfig{Address: "127.0.0.1:0", Upstream: "ftp://python.internal", Token: "t"}
	err = Run(context.Background(), cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	if err == nil || !strings.Contains(err.Error(), "not an http or https URL") {
		t.Fatalf("an ftp upstream: %v", err)
	}
	if _, err := shared.Single().ReadRow(context.Background(), "tr_fastpath_member", spanner.Key{ln.Addr().String()}, []string{"roles"}); err == nil {
		t.Fatal("the node took its ring row")
	}
}

// TestAnEdgeThatCannotListenFailsBeforeTheNodeJoins: the edge binds first,
// so a port another serves on fails the process with no ring row taken,
// and a supplied listener is closed however Run returns.
func TestAnEdgeThatCannotListenFailsBeforeTheNodeJoins(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer taken.Close()
	forget(t, ln)
	cfg := config(ln)
	cfg.Edge = EdgeConfig{Address: taken.Addr().String(), Upstream: "http://python.internal", Token: "t"}
	err = Run(ctx, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	if err == nil || !strings.Contains(err.Error(), "address already in use") {
		t.Fatalf("an edge on a taken port: %v", err)
	}
	if _, err := shared.Single().ReadRow(ctx, "tr_fastpath_member", spanner.Key{ln.Addr().String()}, []string{"roles"}); err == nil {
		t.Fatal("the node took its ring row before the edge failed")
	}
	// A supplied edge listener is closed when the configuration is refused.
	edgeLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cfg = config(ln)
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn}
	if err := Run(ctx, cfg, Clients{Spanner: shared, PubSub: pubSub(t)}); err == nil {
		t.Fatal("an edge without its upstream and token ran")
	}
	if _, err := edgeLn.Accept(); err == nil || !strings.Contains(err.Error(), "closed") {
		t.Fatalf("the supplied listener was not closed: %v", err)
	}
}

// TestTheEdgeAdmitsThroughTheNodesFrontDoorOnceItIsMade: the edge is made
// before the admission node and holds no admitter then; once the node has
// started, the edge's admitter is the node's own front door, which answers
// from the node's switch (no workspace is on, so Off) and checks what it is
// asked (Invalid).
func TestTheEdgeAdmitsThroughTheNodesFrontDoorOnceItIsMade(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ln, edgeLn := listen(t), listen(t)
	cfg := config(ln)
	cfg.Auditor = false
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: "http://python.invalid",
		Token: "token-1"}
	made := make(chan *edge.Edge, 1)
	var before edge.Admitter
	cfg.edgeMade = func(e *edge.Edge) {
		before = e.Admitter()
		made <- e
	}
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	var e *edge.Edge
	select {
	case e = <-made:
	case <-time.After(hang):
		t.Fatal("the edge was not made")
	}
	if before != nil {
		t.Fatalf("the edge held an admitter before the admission node started: %T", before)
	}
	if e.DecideShadowOn() {
		t.Fatal("the decide shadow is on by default")
	}
	var door *frontdoor.FrontDoor
	eventually(t, 20*time.Second, "the edge's admitter", func() (bool, error) {
		a := e.Admitter()
		if a == nil {
			return false, nil
		}
		d, ok := a.(*frontdoor.FrontDoor)
		if !ok {
			return false, fmt.Errorf("the edge's admitter is a %T, not the front door", a)
		}
		door = d
		return true, nil
	})
	ctx := context.Background()
	if got := door.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: storetest.UniqueID("ws"), Request: "r", Estimate: 1,
		Boot: []byte("boot")}); got.Status != frontdoor.Off {
		t.Fatalf("a workspace the switch has off: %+v", got)
	}
	if got := door.Authorize(ctx, frontdoor.AuthorizeOf{}); got.Status != frontdoor.Invalid {
		t.Fatalf("an empty authorize: %+v", got)
	}
	if got := door.Refund(ctx, frontdoor.RefundOf{Envelope: "not-an-envelope", Money: []byte("{}")}); got.Status !=
		frontdoor.Invalid {
		t.Fatalf("a refund of no envelope: %+v", got)
	}
}

// TestAnEdgeWithNoAdmissionNodeHoldsNoAdmitter: the edge's parts alone, with
// no admission node beside them (which Run refuses, so the parts run here
// as Run runs them), serve with no admitter bound, and the edge answers
// none rather than failing.
func TestAnEdgeWithNoAdmissionNodeHoldsNoAdmitter(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ln, edgeLn := listen(t), listen(t)
	defer ln.Close()
	cfg := config(ln)
	cfg.Admission = false
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: "http://python.invalid",
		Token: "token-1"}
	made := make(chan *edge.Edge, 1)
	cfg.edgeMade = func(e *edge.Edge) { made <- e }
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	started := make(chan *parts, 1)
	done := make(chan error, 1)
	go func() {
		done <- lifecycle(ctx, func(p *parts) {
			if err := p.edge(cfg, s); err != nil {
				p.startFailed(ctx, err)
			}
			started <- p
		})
	}()
	p := <-started
	<-p.armed
	var e *edge.Edge
	select {
	case e = <-made:
	case <-time.After(20 * time.Second):
		t.Fatal("the edge was not made")
	}
	client := &http.Client{Timeout: 5 * time.Second}
	eventually(t, 20*time.Second, "the edge serving", func() (bool, error) {
		resp, err := client.Get("http://" + edgeLn.Addr().String() + "/internal/gateway/edge/health")
		if err != nil {
			return false, nil
		}
		resp.Body.Close()
		return resp.StatusCode == http.StatusOK, nil
	})
	if a := e.Admitter(); a != nil {
		t.Fatalf("an edge with no admission node holds a %T", a)
	}
	if a := p.admitter.Load(); a != nil {
		t.Fatalf("the process's holder holds a %T", a)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(20 * time.Second):
		t.Fatal("the process did not stop")
	}
}

// TestTheDecideShadowNeedsTheSnapshotAndThePolicy: -edge-decide-shadow
// decides from both, so it is refused without either; off is the default.
func TestTheDecideShadowNeedsTheSnapshotAndThePolicy(t *testing.T) {
	cfg := Defaults()
	if cfg.Edge.DecideShadow {
		t.Fatal("the defaults run the decide shadow")
	}
	cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	public := base64.RawURLEncoding.EncodeToString(make([]byte, ed25519.PublicKeySize))
	whole := EdgeConfig{Address: "127.0.0.1:2", Upstream: "http://python.internal", Token: "t",
		SnapshotURL: "http://python.internal/internal/fastpath/routing-snapshot",
		PolicyURL:   "http://python.internal/internal/fastpath/edge-policy", SnapshotPublicKey: public,
		SnapshotKid: "routing-snapshot-1", SnapshotPlane: "gcp/us-central1", DecideShadow: true}
	cfg.Edge = whole
	if err := cfg.valid(); err != nil {
		t.Fatalf("a whole decide shadow: %v", err)
	}
	for name, change := range map[string]func(*EdgeConfig){
		"no snapshot": func(e *EdgeConfig) { e.SnapshotURL = "" },
		"no policy":   func(e *EdgeConfig) { e.PolicyURL = "" },
	} {
		cfg.Edge = whole
		change(&cfg.Edge)
		if err := cfg.valid(); err == nil {
			t.Errorf("%s: valid", name)
		}
	}
}

// TestTheDecideShadowRunsOnlyWithItsFlag: with -edge-decide-shadow the
// process makes the edge's decide shadow over its cache and store, and it
// stops with the process.
func TestTheDecideShadowRunsOnlyWithItsFlag(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "2")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"status":"compiling","retry_at":0}`))
	}))
	defer python.Close()
	public, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ln, edgeLn := listen(t), listen(t)
	cfg := config(ln)
	cfg.Auditor = false
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: python.URL, Token: "token-1",
		SnapshotURL: python.URL + "/internal/fastpath/routing-snapshot", SnapshotKid: "routing-snapshot-1",
		SnapshotPublicKey: base64.RawURLEncoding.EncodeToString(public), SnapshotPlane: "gcp/us-central1",
		PolicyURL: python.URL + "/internal/fastpath/edge-policy", DecideShadow: true}
	made := make(chan *edge.Edge, 1)
	cfg.edgeMade = func(e *edge.Edge) { made <- e }
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	select {
	case e := <-made:
		if !e.DecideShadowOn() {
			t.Fatal("-edge-decide-shadow made no decide shadow")
		}
	case <-time.After(20 * time.Second):
		t.Fatal("the edge was not made")
	}
}

// TestTheDecidePathAndItsShadowReadCapsFromTheStore: the process gives the
// edge's decide path and its decide shadow the store as the reader of a
// capped key's rows (docs/design/fast-admission-e2-soft-caps.md section
// 4.3), each with its flag and neither without. With no reader the decide
// path passes every capped key as key_cap.unread and the shadow checks
// none, which a test that only looks for an answer does not see, so the wiring
// is held here. It needs no Spanner: the
// store is only handed on.
func TestTheDecidePathAndItsShadowReadCapsFromTheStore(t *testing.T) {
	s := &store.Store{}
	alert := func(string, string, string) {}
	shadow, decide := edgeDecide(EdgeConfig{DecideShadow: true, Decide: true, DecideCacheWait: time.Millisecond}, nil, s,
		alert)
	if shadow == nil || shadow.Caps != edge.KeyCapReader(s) {
		t.Errorf("the decide shadow's cap reader is not the store: %+v", shadow)
	}
	if decide == nil || decide.Caps != edge.KeyCapReader(s) {
		t.Errorf("the decide path's cap reader is not the store: %+v", decide)
	}
	// The readers they had before are the store too, and the wait the flag's.
	if shadow == nil || shadow.Windows == nil || shadow.Rows == nil || shadow.Credit == nil || shadow.Decides == nil ||
		shadow.Alert == nil {
		t.Errorf("the decide shadow's other readers: %+v", shadow)
	}
	if decide == nil || decide.Windows == nil || decide.Rows == nil || decide.Decides == nil || decide.Alert == nil ||
		decide.CacheWait != time.Millisecond {
		t.Errorf("the decide path's other readers: %+v", decide)
	}
	// Each only with its flag.
	if shadow, decide := edgeDecide(EdgeConfig{DecideShadow: true}, nil, s, alert); shadow == nil || shadow.Caps == nil ||
		decide != nil {
		t.Errorf("the shadow alone: %+v %+v", shadow, decide)
	}
	if shadow, decide := edgeDecide(EdgeConfig{Decide: true}, nil, s, alert); decide == nil || decide.Caps == nil ||
		shadow != nil {
		t.Errorf("the decide path alone: %+v %+v", shadow, decide)
	}
	if shadow, decide := edgeDecide(EdgeConfig{}, nil, s, alert); shadow != nil || decide != nil {
		t.Errorf("neither flag: %+v %+v", shadow, decide)
	}
}

// TestTheEdgesAlertIsAnAlertLineOfItsKind: the decide shadow's critical
// class is written as the auditor's alerts are (an err-priority JSON line),
// labelled with its own kind for its own policy.
func TestTheEdgesAlertIsAnAlertLineOfItsKind(t *testing.T) {
	var b strings.Builder
	writeAlertOf(&b, "snapshot=s policy=p", "the edge would have answered an authorize Python refused: x",
		edge.AlertWouldAdmit)
	line := b.String()
	if !strings.HasPrefix(line, "<3>{") || !strings.Contains(line, `"fastpath_alert":"edge_would_admit_python_refused"`) ||
		!strings.Contains(line, `"subject":"snapshot=s policy=p"`) {
		t.Fatalf("the line: %s", line)
	}
	b.Reset()
	writeAlert(&b, "s", "something else")
	if !strings.Contains(b.String(), `"fastpath_alert":"other"`) {
		t.Fatalf("the auditor's path: %s", b.String())
	}
}

// TestAProcessStopsWhileTheDecideShadowFollowsARequest: a process told to
// stop while an authorize is with Python (and the decide shadow follows
// it) answers it, compares it, and only then closes the cache, stopping
// cleanly.
func TestAProcessStopsWhileTheDecideShadowFollowsARequest(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	arrived := make(chan struct{}, 1)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			w.Header().Set("Retry-After", "2")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"status":"compiling","retry_at":0}`))
			return
		}
		select {
		case arrived <- struct{}{}:
		default:
		}
		time.Sleep(time.Second)
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":{"code":401,"message":"Invalid API key","type":"invalid_api_key","source":"router"}}`))
	}))
	defer python.Close()
	public, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ln, edgeLn := listen(t), listen(t)
	cfg := config(ln)
	cfg.Auditor = false
	cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: python.URL, Token: "token-1",
		SnapshotURL: python.URL + "/internal/fastpath/routing-snapshot", SnapshotKid: "routing-snapshot-1",
		SnapshotPublicKey: base64.RawURLEncoding.EncodeToString(public), SnapshotPlane: "gcp/us-central1",
		PolicyURL: python.URL + "/internal/fastpath/edge-policy", DecideShadow: true}
	made := make(chan *edge.Edge, 1)
	cfg.edgeMade = func(e *edge.Edge) { made <- e }
	stop := start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	var e *edge.Edge
	select {
	case e = <-made:
	case <-time.After(20 * time.Second):
		t.Fatal("the edge was not made")
	}
	client := &http.Client{Timeout: 20 * time.Second}
	answered := make(chan int, 1)
	go func() {
		req, _ := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/authorize",
			strings.NewReader(`{"api_key_lookup_hash":"lookup-1","model":"m"}`))
		req.Header.Set(edge.TokenHeader, "token-1")
		req.Header.Set("Content-Type", "application/json")
		// A boot header the edge reads the body for, though it does not
		// verify: the body names the key Python's 401 evicts.
		req.Header.Set(edge.BootHeader, "kid=boot-unknown")
		resp, err := client.Do(req)
		if err != nil {
			answered <- 0
			return
		}
		resp.Body.Close()
		answered <- resp.StatusCode
	}()
	select {
	case <-arrived:
	case <-time.After(20 * time.Second):
		t.Fatal("the authorize did not reach Python")
	}
	stop() // fails the test if the process does not stop cleanly
	if got := <-answered; got != http.StatusUnauthorized {
		t.Fatalf("the enclave got %d, not Python's 401", got)
	}
	got := e.DecideShadowCounts()
	if got.Classes["passed.boot.signature"] != 1 || got.Evictions != 1 {
		t.Fatalf("the followed request was not compared before the stop: %+v", got)
	}
}

type servicePipeListener struct {
	addr    net.Addr
	conns   chan net.Conn
	closed  chan struct{}
	once    sync.Once
	accepts atomic.Int64
}

func newServicePipeListener(port int) *servicePipeListener {
	return &servicePipeListener{
		addr:   &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port},
		conns:  make(chan net.Conn),
		closed: make(chan struct{}),
	}
}

func (l *servicePipeListener) Accept() (net.Conn, error) {
	l.accepts.Add(1)
	select {
	case c := <-l.conns:
		return c, nil
	case <-l.closed:
		return nil, net.ErrClosed
	}
}

func (l *servicePipeListener) Close() error {
	l.once.Do(func() { close(l.closed) })
	return nil
}

func (l *servicePipeListener) Addr() net.Addr { return l.addr }

func (l *servicePipeListener) dial(ctx context.Context, _, _ string) (net.Conn, error) {
	select {
	case <-l.closed:
		return nil, net.ErrClosed
	default:
	}
	client, server := net.Pipe()
	select {
	case l.conns <- server:
		return client, nil
	case <-l.closed:
		_ = client.Close()
		_ = server.Close()
		return nil, net.ErrClosed
	case <-ctx.Done():
		_ = client.Close()
		_ = server.Close()
		return nil, ctx.Err()
	}
}

type lockedLog struct {
	mu    sync.Mutex
	lines []string
	hook  func(line string)
}

func (l *lockedLog) logf(format string, args ...any) {
	line := fmt.Sprintf(format, args...)
	l.mu.Lock()
	hook := l.hook
	l.lines = append(l.lines, line)
	l.mu.Unlock()
	if hook != nil {
		hook(line)
	}
}

func (l *lockedLog) with(prefix string) []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	var out []string
	for _, line := range l.lines {
		if strings.HasPrefix(line, prefix) {
			out = append(out, line)
		}
	}
	return out
}

type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) lines() []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	text := strings.TrimSpace(b.buf.String())
	if text == "" {
		return nil
	}
	return strings.Split(text, "\n")
}

type serviceSettleRows struct {
	mu sync.Mutex
	by map[string]store.SettleRow
}

func (r *serviceSettleRows) ReadSettleRow(_ context.Context, id string) (store.SettleRow, bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	row, ok := r.by[id]
	return row, ok, nil
}

func (r *serviceSettleRows) ReadSettleRowAt(_ context.Context, id string, _ time.Time) (store.SettleRow, bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	row, ok := r.by[id]
	return row, ok, nil
}

type serviceSettleRecords struct {
	mu          sync.Mutex
	stagedHook  func(ctx context.Context, auth string, digest []byte) (store.StagedRecord, bool, error)
	recordsHook func(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error)
}

func (r *serviceSettleRecords) ReadStaged(ctx context.Context, auth string, digest []byte) (store.StagedRecord, bool, error) {
	r.mu.Lock()
	hook := r.stagedHook
	r.mu.Unlock()
	if hook != nil {
		return hook(ctx, auth, digest)
	}
	return store.StagedRecord{}, false, nil
}

func (r *serviceSettleRecords) ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error) {
	r.mu.Lock()
	hook := r.recordsHook
	r.mu.Unlock()
	if hook != nil {
		return hook(ctx, authIDs)
	}
	return map[string]store.LeaseRecord{}, nil
}

type serviceSettleAdmitter struct {
	dispFn func(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer
}

func (a *serviceSettleAdmitter) Authorize(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
	return frontdoor.Authorized{Status: frontdoor.Busy}
}
func (a *serviceSettleAdmitter) Heartbeat(context.Context, frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
	return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
}
func (a *serviceSettleAdmitter) Refund(context.Context, frontdoor.RefundOf) frontdoor.TerminalAnswer {
	return frontdoor.TerminalAnswer{Status: frontdoor.Won}
}
func (a *serviceSettleAdmitter) SettleByOwner(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
	return frontdoor.TerminalAnswer{Status: frontdoor.Failed}, ""
}
func (a *serviceSettleAdmitter) Disposition(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
	if a.dispFn != nil {
		return a.dispFn(ctx, d)
	}
	return frontdoor.DispositionAnswer{Status: frontdoor.Pending}
}
func (a *serviceSettleAdmitter) Enabled(string) bool { return true }

type serviceSettleFixture struct {
	body         string
	now          int64
	row          store.SettleRow
	won          string
	charge       int64
	otherDigest  []byte
	policyPub    []byte
	snapshotPub  []byte
	pubKeyBase64 string
	kid          string
	authID       string
}

func loadServiceSettleFixture(t *testing.T) serviceSettleFixture {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_settles_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name  string `json:"name"`
		Body  string `json:"body"`
		Now   int64  `json:"now"`
		Rules struct {
			Keys []struct {
				Kid       string `json:"kid"`
				PublicKey string `json:"public_key"`
				Issuer    string `json:"issuer"`
				Audience  string `json:"audience"`
			} `json:"keys"`
			JournalRegion string `json:"journal_region"`
			Epoch         int64  `json:"epoch"`
			Decide        bool   `json:"decide"`
		} `json:"rules"`
		Row struct {
			AuthorizationID           string  `json:"authorization_id"`
			WorkspaceID               string  `json:"workspace_id"`
			KeyHash                   string  `json:"key_hash"`
			ReservationID             *string `json:"reservation_id"`
			ModelID                   string  `json:"model_id"`
			Provider                  string  `json:"provider"`
			UsageType                 string  `json:"usage_type"`
			EstimatedMicrodollars     int64   `json:"estimated_microdollars"`
			Settled                   bool    `json:"settled"`
			CreatedAt                 string  `json:"created_at"`
			Payload                   *string `json:"payload"`
			IdempotencyFingerprint    *string `json:"idempotency_fingerprint"`
			FinalizationOutcome       *string `json:"finalization_outcome"`
			FinalizedCostMicrodollars *int64  `json:"finalized_cost_microdollars"`
			StartedAt                 *string `json:"started_at"`
			HeartbeatSeq              *int64  `json:"heartbeat_seq"`
			HeartbeatAt               *string `json:"heartbeat_at"`
			HeartbeatHash             *string `json:"heartbeat_hash"`
			SelectedEndpointID        *string `json:"selected_endpoint_id"`
			DeliveredUsage            *string `json:"delivered_usage"`
			PricingSnapshot           *string `json:"pricing_snapshot"`
			StageDBootKid             *string `json:"stage_d_boot_kid"`
			InvocationNonce           *string `json:"invocation_nonce"`
			GatewayRequestID          *string `json:"gateway_request_id"`
			ZeroReapAt                *string `json:"zero_reap_at"`
			FinalizedGenerationID     *string `json:"finalized_generation_id"`
			LeaseMark                 *string `json:"lease_mark"`
			LeaseID                   *string `json:"lease_id"`
		} `json:"row"`
		Settle struct {
			Endpoint string `json:"endpoint"`
			Model    string `json:"model"`
			Provider string `json:"provider"`
		} `json:"settle"`
		ProviderName string `json:"provider_name"`
		Expect       struct {
			Ask *struct {
				Charge int64  `json:"charge"`
				Full   string `json:"full"`
				Won    string `json:"won"`
				Row    struct {
					Admission string `json:"Admission"`
					Lease     string `json:"Lease"`
					EndOfLife string `json:"EndOfLife"`
				} `json:"row"`
			} `json:"ask"`
		} `json:"expect"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	idx := -1
	for i := range cases {
		if cases[i].Name == "chat_stream_minimal" {
			idx = i
			break
		}
	}
	if idx < 0 {
		t.Fatal("missing chat_stream_minimal vector")
	}
	c := cases[idx]
	created, err := time.Parse(time.RFC3339Nano, c.Row.CreatedAt)
	if err != nil {
		t.Fatal(err)
	}
	ns := func(s *string) spanner.NullString {
		if s == nil {
			return spanner.NullString{}
		}
		return spanner.NullString{StringVal: *s, Valid: true}
	}
	ni := func(n *int64) spanner.NullInt64 {
		if n == nil {
			return spanner.NullInt64{}
		}
		return spanner.NullInt64{Int64: *n, Valid: true}
	}
	nt := func(s *string) spanner.NullTime {
		if s == nil {
			return spanner.NullTime{}
		}
		at, err := time.Parse(time.RFC3339Nano, *s)
		if err != nil {
			t.Fatal(err)
		}
		return spanner.NullTime{Time: at.UTC(), Valid: true}
	}
	eol, err := time.Parse(time.RFC3339Nano, c.Expect.Ask.Row.EndOfLife)
	if err != nil {
		t.Fatal(err)
	}
	sealed, err := frontdoor.Seal(bytes.Repeat([]byte{0x42}, frontdoor.MinKeySize), frontdoor.Envelope{
		Auth:      "lease-svc-auth-1",
		Workspace: c.Row.WorkspaceID,
		Lease:     *c.Row.LeaseID,
		Owner:     "owner-svc-1",
		Estimate:  c.Row.EstimatedMicrodollars,
		Stream:    true,
		EndOfLife: eol.UTC(),
		Admission: c.Expect.Ask.Row.Admission,
	})
	if err != nil {
		t.Fatal(err)
	}
	payload := strings.Replace(*c.Row.Payload, `"ENVELOPE|streams"`, `"`+sealed+`"`, 1)
	row := store.SettleRow{
		AuthorizationID:           c.Row.AuthorizationID,
		WorkspaceID:               c.Row.WorkspaceID,
		KeyHash:                   c.Row.KeyHash,
		ReservationID:             ns(c.Row.ReservationID),
		ModelID:                   c.Row.ModelID,
		Provider:                  c.Row.Provider,
		UsageType:                 c.Row.UsageType,
		EstimatedMicrodollars:     c.Row.EstimatedMicrodollars,
		Settled:                   c.Row.Settled,
		CreatedAt:                 created.UTC(),
		Payload:                   spanner.NullString{StringVal: payload, Valid: true},
		IdempotencyFingerprint:    ns(c.Row.IdempotencyFingerprint),
		FinalizationOutcome:       ns(c.Row.FinalizationOutcome),
		FinalizedCostMicrodollars: ni(c.Row.FinalizedCostMicrodollars),
		StartedAt:                 nt(c.Row.StartedAt),
		HeartbeatSeq:              ni(c.Row.HeartbeatSeq),
		HeartbeatAt:               nt(c.Row.HeartbeatAt),
		HeartbeatHash:             ns(c.Row.HeartbeatHash),
		SelectedEndpointID:        ns(c.Row.SelectedEndpointID),
		DeliveredUsage:            ns(c.Row.DeliveredUsage),
		PricingSnapshot:           ns(c.Row.PricingSnapshot),
		StageDBootKid:             ns(c.Row.StageDBootKid),
		InvocationNonce:           ns(c.Row.InvocationNonce),
		GatewayRequestID:          ns(c.Row.GatewayRequestID),
		ZeroReapAt:                nt(c.Row.ZeroReapAt),
		FinalizedGenerationID:     ns(c.Row.FinalizedGenerationID),
		LeaseMark:                 ns(c.Row.LeaseMark),
		LeaseID:                   ns(c.Row.LeaseID),
	}

	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	kid := "routing-snapshot-svc-1"
	b64url := base64.RawURLEncoding.EncodeToString

	// Build and sign the edge policy publication.
	ekeys := make([]routingsnapshot.EdgeSettleKey, len(c.Rules.Keys))
	for i, k := range c.Rules.Keys {
		ekeys[i] = routingsnapshot.EdgeSettleKey{Aud: k.Audience, Iss: k.Issuer, Kid: k.Kid, PublicKey: k.PublicKey}
	}
	slices.SortFunc(ekeys, func(a, b routingsnapshot.EdgeSettleKey) int { return strings.Compare(a.Kid, b.Kid) })
	var decideRoute *bool
	if c.Rules.Decide {
		tr := true
		decideRoute = &tr
	}
	pol := routingsnapshot.EdgePolicy{
		V:                                 1,
		Kind:                              routingsnapshot.PolicyKind,
		Plane:                             routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		IssuedAt:                          c.Now - 5,
		RefreshAt:                         c.Now - 5 + routingsnapshot.PolicyRefreshSeconds,
		NotAfter:                          c.Now - 5 + routingsnapshot.PolicyLifetimeSeconds,
		AcceptedImageDigests:              []string{},
		StageD:                            routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
		FastpathPilotWorkspaces:           []string{},
		FastpathPilotRegions:              []string{"us-central1"},
		GatewayAuthorizeMaxInFlightPerKey: 10,
		AsyncSettleShadowWorkspaces:       []string{},
		ConfiguredRegions:                 []string{"us-central1"},
		PrimaryRegion:                     "us-central1",
		InternalModels:                    []string{},
		AsyncSettle: &routingsnapshot.AsyncSettle{
			AdmissionEnabled: true, TicketAuthority: true, TypedRecords: true,
		},
		FastpathEdgeSettles: &routingsnapshot.EdgeSettles{
			DecideRoute: decideRoute, Epoch: c.Rules.Epoch, JournalRegion: c.Rules.JournalRegion, Keys: ekeys,
		},
	}
	polRaw, err := json.Marshal(pol)
	if err != nil {
		t.Fatal(err)
	}
	polTree, err := pyjson.Decode(polRaw)
	if err != nil {
		t.Fatal(err)
	}
	polBody, err := pyjson.Canonical(polTree)
	if err != nil {
		t.Fatal(err)
	}
	polSum := sha256.Sum256(polBody)
	polHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, kid, routingsnapshot.PolicyTyp)
	polClaims, err := json.Marshal(routingsnapshot.PolicyClaims{
		Aud: edge.SnapshotAudience, Iss: edge.SnapshotIssuer, IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter,
		Plane: pol.Plane, SHA256: hex.EncodeToString(polSum[:]), Size: int64(len(polBody)), V: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	polSigning := b64url([]byte(polHdr)) + "." + b64url(polClaims)
	polManifest := polSigning + "." + b64url(ed25519.Sign(priv, []byte(polSigning)))
	policyPub := []byte(fmt.Sprintf(`{"body":%q,"kind":"tr-edge-policy-publication","manifest":%q,"v":1}`,
		base64.StdEncoding.EncodeToString(polBody), polManifest))

	// Build and sign the routing snapshot publication.
	compiledAt := c.Now - 60
	notAfter := compiledAt + 3600
	bv := true
	snap := routingsnapshot.Snapshot{
		V: 3, Kind: "tr-routing-snapshot", CompiledAt: compiledAt, NotAfter: notAfter,
		EpochSeconds: 3600, SourceRevision: "test-rev", Plane: routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		Settings: routingsnapshot.Settings{
			Regions: []string{"us-central1"}, PrimaryRegion: "us-central1",
			RegionPayload: []routingsnapshot.RegionEntry{{
				ID: "us-central1", Name: "us-central1", Primary: true, Enabled: true, APIBaseURL: "https://api.example.com",
			}},
			StageD:                 routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
			RequestRecordWriteMode: "typed",
		},
		Providers: []routingsnapshot.Provider{{Slug: c.Settle.Provider, Name: c.ProviderName, BYOKStorageSlugs: []string{}}},
		Models:    []routingsnapshot.Model{{ID: c.Settle.Model, Provider: c.Settle.Provider, SupportsChat: true}},
		Endpoints: []routingsnapshot.Endpoint{{
			ID: c.Settle.Endpoint, ModelID: c.Settle.Model, Provider: c.Settle.Provider, UsageType: "Credits",
			UpstreamModel: c.Settle.Model, SupportedParameters: []string{}, InputModalities: []string{"text"},
			Privacy:        routingsnapshot.Privacy{Meets: []int64{}},
			GatewayRegions: routingsnapshot.GatewayRegions{Deny: []string{}},
			Epochs: []routingsnapshot.Epoch{{
				StartsAt: compiledAt, BillingValid: &bv,
				Price: routingsnapshot.Price{
					EndpointID: c.Settle.Endpoint, PriceHistoryVersion: 1, Tiers: []routingsnapshot.Tier{},
					Rounding: "half_up_per_million",
				},
			}},
			Response: routingsnapshot.EndpointResponse{
				InferenceLocation: routingsnapshot.InferenceLocation{
					AdvertisedRegions: []string{}, ProviderDeclaredLocations: []string{},
				},
			},
		}},
		Aliases: routingsnapshot.Aliases{
			RouterPrefixRewrites: []routingsnapshot.PrefixRewrite{}, RouterBaseRewrites: map[string]string{},
			AliasTargets: map[string]string{}, DatedSuffixPattern: `-\d{4}-\d{2}-\d{2}$`,
			VariantSuffixes: []routingsnapshot.VariantSuffix{}, ProviderAliases: map[string]string{},
			ProviderGroupAliases: map[string][]string{}, RouterProviderSlugs: []string{}, PrivacyTiers: map[string]int64{},
		},
		Parameters: routingsnapshot.Parameters{
			CapabilityRequired: map[string][]string{}, Aliases: map[string][]string{}, RouteDeclared: [][]string{},
		},
		RequestedModels: []routingsnapshot.RequestedModel{}, DecisionChains: map[string][]string{},
		Ranking: routingsnapshot.Ranking{
			Default: map[string]int64{}, Latency: map[string]int64{}, Throughput: map[string]int64{},
			PrepaidMinRank: map[string]int64{}, ModelProviderPreference: map[string]map[string]int64{},
			ModelWorkload: routingsnapshot.ModelWorkloadRanking{Version: 1, Workloads: map[string]map[string]map[string]int64{}},
		},
		Fees: routingsnapshot.Fees{ReceiptRounding: "ceil_ratio", TokenRounding: "half_up_per_million"},
	}
	snapRaw, err := json.Marshal(snap)
	if err != nil {
		t.Fatal(err)
	}
	snapTree, err := pyjson.Decode(snapRaw)
	if err != nil {
		t.Fatal(err)
	}
	snapBody, err := pyjson.Dumps(snapTree, pyjson.Options{SortKeys: false, EnsureASCII: true})
	if err != nil {
		t.Fatal(err)
	}
	snapSum := sha256.Sum256(snapBody)
	snapHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, kid, routingsnapshot.Typ)
	snapClaims, err := json.Marshal(routingsnapshot.Claims{
		Aud: edge.SnapshotAudience, CompiledAt: compiledAt, Iss: edge.SnapshotIssuer,
		NotAfter: notAfter, Plane: snap.Plane, SHA256: hex.EncodeToString(snapSum[:]),
		Size: int64(len(snapBody)), SourceRevision: "test-rev", V: 3,
	})
	if err != nil {
		t.Fatal(err)
	}
	snapSigning := b64url([]byte(snapHdr)) + "." + b64url(snapClaims)
	snapManifest := snapSigning + "." + b64url(ed25519.Sign(priv, []byte(snapSigning)))
	snapshotPub, err := json.Marshal(map[string]any{
		"v": 1, "kind": "tr-routing-snapshot-publication", "manifest": snapManifest,
		"body": base64.StdEncoding.EncodeToString(snapBody), "refresh_at": compiledAt + 3600,
	})
	if err != nil {
		t.Fatal(err)
	}
	otherDigest := sha256.Sum256([]byte("other-record-bytes"))

	return serviceSettleFixture{
		body:         c.Body,
		now:          c.Now,
		row:          row,
		won:          c.Expect.Ask.Won,
		charge:       c.Expect.Ask.Charge,
		otherDigest:  otherDigest[:],
		policyPub:    policyPub,
		snapshotPub:  snapshotPub,
		pubKeyBase64: b64url(pub),
		kid:          kid,
		authID:       c.Row.AuthorizationID,
	}
}

type serviceEdgeRun struct {
	edgeLn   *servicePipeListener
	client   *http.Client
	alerts   *lockedBuffer
	logs     *lockedLog
	rows     *serviceSettleRows
	records  *serviceSettleRecords
	admitter *serviceSettleAdmitter
	parts    *parts
	cancel   context.CancelFunc
	done     chan error
}

func startServiceEdgeInBubble(
	t *testing.T,
	fx serviceSettleFixture,
	serveRules bool,
	pyHandler func(w http.ResponseWriter, r *http.Request),
	cfgMut func(*Config),
	partsMut func(*parts),
) *serviceEdgeRun {
	t.Helper()
	alerts := &lockedBuffer{}
	savedAlerts := alertOutput
	alertOutput = alerts
	t.Cleanup(func() { alertOutput = savedAlerts })

	logs := &lockedLog{}
	rows := &serviceSettleRows{by: map[string]store.SettleRow{fx.row.AuthorizationID: fx.row}}
	records := &serviceSettleRecords{}
	admitter := &serviceSettleAdmitter{
		dispFn: func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled",
				Cost: fx.charge, CostKnown: true, Digest: fx.otherDigest,
			}
		},
	}

	polReady, snapReady := make(chan struct{}), make(chan struct{})
	var polOnce, snapOnce sync.Once
	upLn := newServicePipeListener(19101)
	upSrv := &httptest.Server{
		Listener: upLn,
		Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch {
			case r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/edge-policy":
				if !serveRules {
					w.Header().Set("Retry-After", "60")
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(`{"status":"compiling","retry_at":0}`))
					polOnce.Do(func() { close(polReady) })
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write(fx.policyPub)
				polOnce.Do(func() { close(polReady) })
			case r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/routing-snapshot":
				if !serveRules {
					w.Header().Set("Retry-After", "60")
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(`{"status":"compiling","retry_at":0}`))
					snapOnce.Do(func() { close(snapReady) })
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write(fx.snapshotPub)
				snapOnce.Do(func() { close(snapReady) })
			default:
				pyHandler(w, r)
			}
		})},
	}
	upSrv.Start()
	t.Cleanup(upSrv.Close)

	upTr := &http.Transport{DisableCompression: true, DialContext: upLn.dial}
	t.Cleanup(upTr.CloseIdleConnections)

	oldNew := newEdge
	t.Cleanup(func() { newEdge = oldNew })
	newEdge = func(c edge.Config) (*edge.Edge, error) {
		c.Transport = upTr
		c.Logf = logs.logf
		c.ShadowEvery = time.Minute
		c.Snapshot.Interval = time.Hour
		c.Policy.Interval = time.Hour
		if c.Settles != nil {
			c.Settles.Rows = rows
			c.Settles.Records = records
		}
		if c.Heartbeats != nil {
			c.Heartbeats.Rows = rows
		}
		return oldNew(c)
	}

	edgeLn := newServicePipeListener(19102)
	cfg := Defaults()
	cfg.Edge = EdgeConfig{
		Address:           edgeLn.Addr().String(),
		Listener:          edgeLn,
		Upstream:          upSrv.URL,
		Token:             "token-1",
		SnapshotURL:       upSrv.URL + "/internal/fastpath/routing-snapshot",
		PolicyURL:         upSrv.URL + "/internal/fastpath/edge-policy",
		SnapshotKid:       fx.kid,
		SnapshotPublicKey: fx.pubKeyBase64,
		SnapshotPlane:     "gcp/us-central1",
	}
	cfg.edgeClock = func() time.Time { return time.Unix(fx.now, 0).UTC() }
	if cfgMut != nil {
		cfgMut(&cfg)
	}

	ctx, cancel := context.WithCancel(context.Background())
	started := make(chan *parts, 1)
	done := make(chan error, 1)
	go func() {
		done <- lifecycle(ctx, func(p *parts) {
			p.failStop = cmp.Or(cfg.failStop, FailStop)
			p.exit = cfg.Exit
			if partsMut != nil {
				partsMut(p)
			}
			p.admitter.Bind(admitter)
			if err := p.edge(cfg, &store.Store{}); err != nil {
				p.startFailed(ctx, err)
			}
			started <- p
		})
	}()
	p := <-started
	<-p.armed
	<-polReady
	<-snapReady
	synctest.Wait()

	clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
	t.Cleanup(clientTr.CloseIdleConnections)
	return &serviceEdgeRun{
		edgeLn:   edgeLn,
		client:   &http.Client{Transport: clientTr},
		alerts:   alerts,
		logs:     logs,
		rows:     rows,
		records:  records,
		admitter: admitter,
		parts:    p,
		cancel:   cancel,
		done:     done,
	}
}

func (r *serviceEdgeRun) postSettle(t *testing.T, body string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, "http://"+r.edgeLn.Addr().String()+"/internal/gateway/settle", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(edge.TokenHeader, "token-1")
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-TR-Settlement-Mode", "async-v1")
	resp, err := r.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.ReadAll(resp.Body)
	resp.Body.Close()
}

// TestServiceStopsEdgeMinuteWorkerBeforeWaitSettles: the service stops the
// edge's minute worker and waits until it returns before running WaitSettles,
// so neither a pending difference held during a periodic lookup nor a periodic
// flush with no rules can lose a difference or write totals after last=1.
func TestServiceStopsEdgeMinuteWorkerBeforeWaitSettles(t *testing.T) {
	fx := loadServiceSettleFixture(t)
	const totalPrefix = "fastpath edge settles total: metric=edge_settles "

	t.Run("pending difference in periodic lookup is drained before last=1", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			r := startServiceEdgeInBubble(t, fx, true, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(fx.won))
			}, nil, nil)

			// Send one settle whose digest differs; initial lookup misses so it queues.
			r.postSettle(t, fx.body)
			synctest.Wait()
			wantDiff := "<3>fastpath.settle_differs authorization_id=" + fx.authID + " what=record python=200 members=-"
			if got := r.alerts.lines(); len(got) != 1 || got[0] != wantDiff {
				t.Fatalf("lines before the lookup's end: %v, want [%q]", got, wantDiff)
			}

			// Block the periodic retry's lookup (ignoring ctx until released) so
			// the minute worker holds the pending diff off the queue during stop.
			inLookup := make(chan struct{})
			releaseLookup := make(chan struct{})
			unblockLookup := sync.OnceFunc(func() { close(releaseLookup) })
			var stopErr error
			waitDone := sync.OnceFunc(func() { stopErr = <-r.done })
			defer func() {
				unblockLookup()
				r.cancel()
				waitDone()
			}()
			var lookupOnce sync.Once
			r.records.mu.Lock()
			r.records.stagedHook = func(context.Context, string, []byte) (store.StagedRecord, bool, error) {
				lookupOnce.Do(func() {
					close(inLookup)
					<-releaseLookup
				})
				return store.StagedRecord{}, false, nil
			}
			r.records.mu.Unlock()

			time.Sleep(time.Minute)
			<-inLookup

			// Begin service shutdown while the minute worker owns the diff.
			r.cancel()
			synctest.Wait()
			select {
			case err := <-r.done:
				t.Fatalf("service stopped while periodic lookup still ran: %v", err)
			default:
			}
			if totals := r.logs.with(totalPrefix); len(totals) != 1 || !strings.Contains(totals[0], " last=0 ") {
				t.Fatalf("totals before minute worker returned: %v, want one last=0 line", totals)
			}

			unblockLookup()
			waitDone()
			if stopErr != nil {
				t.Fatalf("service stop error: %v", stopErr)
			}

			wantMembers := "<3>fastpath.settle_record_members authorization_id=" + fx.authID + " members=unread"
			alerts := r.alerts.lines()
			if len(alerts) != 2 || alerts[0] != wantDiff || alerts[1] != wantMembers {
				t.Fatalf("alerts=%v, want [%q %q]", alerts, wantDiff, wantMembers)
			}
			totals := r.logs.with(totalPrefix)
			if len(totals) == 0 || !strings.Contains(totals[len(totals)-1], " last=1 ") {
				t.Fatalf("totals=%v, want last line to have last=1", totals)
			}
			for i, line := range totals {
				if strings.Contains(line, " last=1 ") && i != len(totals)-1 {
					t.Fatalf("totals line written after last=1: %v", totals)
				}
			}
		})
	})

	t.Run("periodic flush with no rules cannot overtake last=1", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			r := startServiceEdgeInBubble(t, fx, false, func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			}, nil, nil)

			inFlush := make(chan struct{})
			releaseFlush := make(chan struct{})
			unblockFlush := sync.OnceFunc(func() { close(releaseFlush) })
			var stopErr error
			waitDone := sync.OnceFunc(func() { stopErr = <-r.done })
			defer func() {
				unblockFlush()
				r.cancel()
				waitDone()
			}()
			var flushOnce sync.Once
			r.logs.mu.Lock()
			r.logs.hook = func(line string) {
				if strings.HasPrefix(line, "fastpath edge settles: ") {
					flushOnce.Do(func() {
						close(inFlush)
						<-releaseFlush
					})
				}
			}
			r.logs.mu.Unlock()

			time.Sleep(time.Minute)
			<-inFlush

			r.cancel()
			synctest.Wait()
			if totals := r.logs.with(totalPrefix); len(totals) != 0 {
				t.Fatalf("last=1 overtook periodic flush: %v", totals)
			}

			unblockFlush()
			waitDone()
			if stopErr != nil {
				t.Fatalf("service stop error: %v", stopErr)
			}

			totals := r.logs.with(totalPrefix)
			if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") || !strings.Contains(totals[1], " last=1 ") {
				t.Fatalf("totals=%v, want [last=0, last=1]", totals)
			}
		})
	})
}

// TestServiceFinalSettleDrainFitsInsideFailStop: the final retry of sixteen
// pending settle differences after a 24-second HTTP drain fits inside FailStop
// using the bound derived from FailStop and defaultStopping, writes all
// sixteen unread difference lines, and writes the last=1 totals line.
func TestServiceFinalSettleDrainFitsInsideFailStop(t *testing.T) {
	if bound := settleDrainBound(FailStop, Defaults().Stopping); bound <= 0 || Defaults().Stopping+5*time.Second+bound > FailStop {
		t.Fatalf("settleDrainBound(FailStop, Stopping) = %v, Stopping=%v FailStop=%v", bound, Defaults().Stopping, FailStop)
	}
	if bound := settleDrainBound(600*time.Millisecond, 300*time.Millisecond); bound != 100*time.Millisecond {
		t.Fatalf("short settleDrainBound = %v, want 100ms", bound)
	}
	// Each of its rules: the defaults for what is not given, a third of what
	// is left after Stopping, never more than the default's third, and none
	// where Stopping leaves nothing.
	third := (FailStop - defaultStopping) / 3
	for _, c := range []struct {
		name               string
		failStop, stopping time.Duration
		want               time.Duration
	}{
		{"both defaults", 0, 0, third},
		{"the default stop", FailStop, 0, third},
		{"the default fail stop", 0, 10 * time.Second, third},
		{"a long fail stop has the default's third", 10 * time.Minute, defaultStopping, third},
		{"a third of what is left", 31 * time.Second, defaultStopping, 2 * time.Second},
		{"a stop as long as the fail stop", FailStop, FailStop, 0},
		{"a stop past the fail stop", FailStop, FailStop + time.Second, 0},
		{"a short stop past a short fail stop", 600 * time.Millisecond, 700 * time.Millisecond, 0},
	} {
		if got := settleDrainBound(c.failStop, c.stopping); got != c.want {
			t.Errorf("%s: settleDrainBound(%v, %v) = %v, want %v", c.name, c.failStop, c.stopping, got, c.want)
		}
	}

	fx := loadServiceSettleFixture(t)
	const totalPrefix = "fastpath edge settles total: metric=edge_settles "

	bubble.Test(t, func(t *testing.T) {
		var failStopExited, stopped atomic.Bool
		slowEntered := make(chan struct{})
		r := startServiceEdgeInBubble(t, fx, true, func(w http.ResponseWriter, req *http.Request) {
			if req.URL.Path == "/internal/gateway/slow" {
				close(slowEntered)
				time.Sleep(24 * time.Second)
				w.WriteHeader(http.StatusOK)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(fx.won))
		}, func(cfg *Config) {
			cfg.Exit = func(int) {
				if !stopped.Load() {
					failStopExited.Store(true)
				}
			}
		}, nil)

		// Queue sixteen pending settle differences.
		for range 16 {
			r.postSettle(t, fx.body)
		}
		synctest.Wait()
		early := r.alerts.lines()
		if len(early) != 16 {
			t.Fatalf("%d difference lines before the stop, want 16", len(early))
		}
		wantDiff := "<3>fastpath.settle_differs authorization_id=" + fx.authID + " what=record python=200 members=-"
		for i, line := range early {
			if line != wantDiff {
				t.Fatalf("early[%d]=%q, want %q", i, line, wantDiff)
			}
		}

		// Every lookup during shutdown stalls until its context expires.
		r.records.mu.Lock()
		r.records.stagedHook = func(ctx context.Context, _ string, _ []byte) (store.StagedRecord, bool, error) {
			<-ctx.Done()
			return store.StagedRecord{}, false, ctx.Err()
		}
		r.records.recordsHook = func(ctx context.Context, _ []string) (map[string]store.LeaseRecord, error) {
			<-ctx.Done()
			return nil, ctx.Err()
		}
		r.records.mu.Unlock()

		// Hold one HTTP request open for 24 seconds during shutdown.
		slowDone := make(chan struct{})
		go func() {
			defer close(slowDone)
			req, _ := http.NewRequest(http.MethodGet, "http://"+r.edgeLn.Addr().String()+"/internal/gateway/slow", nil)
			req.Header.Set(edge.TokenHeader, "token-1")
			resp, err := r.client.Do(req)
			if err == nil {
				_, _ = io.ReadAll(resp.Body)
				resp.Body.Close()
			}
		}()
		<-slowEntered

		// Trigger a process failure (arming FailStop at 40 s) while the 24 s
		// HTTP request and 16 stalled pending diffs are in flight.
		beganStop := time.Now()
		r.parts.fail(errors.New("injected failure"))
		err := <-r.done
		stopped.Store(true)
		elapsed := time.Since(beganStop)
		<-slowDone

		if err == nil || !strings.Contains(err.Error(), "injected failure") {
			t.Fatalf("lifecycle err=%v, want injected failure", err)
		}
		if failStopExited.Load() {
			t.Fatalf("FailStop fired after %v before WaitSettles finished", elapsed)
		}
		// http.Server.Shutdown polls active connections with up to 500 ms backoff
		// after the 24 s handler finishes, then WaitSettles runs up to its bound.
		wantMin := 24*time.Second + settleDrainBound(FailStop, Defaults().Stopping)
		if elapsed < wantMin || elapsed > wantMin+time.Second || elapsed >= FailStop {
			t.Fatalf("stop took %v, want in [%v, %v] (under FailStop %v)", elapsed, wantMin, wantMin+time.Second, FailStop)
		}
		alerts := r.alerts.lines()[len(early):]
		if len(alerts) != 16 {
			t.Fatalf("got %d unread record lines, want 16: %v", len(alerts), alerts)
		}
		wantMembers := "<3>fastpath.settle_record_members authorization_id=" + fx.authID + " members=unread"
		for i, line := range alerts {
			if line != wantMembers {
				t.Fatalf("alert[%d]=%q, want %q", i, line, wantMembers)
			}
		}
		totals := r.logs.with(totalPrefix)
		if len(totals) != 1 || !strings.Contains(totals[0], " last=1 ") ||
			!strings.Contains(totals[0], `totals={"arrived":16,"differs":16}`) {
			t.Fatalf("totals=%v", totals)
		}
	})
}

// TestServiceSettleDiffWritesErrorPriorityToAlertOutput: the service wires
// Settles.LogDiff so difference lines are written to alertOutput with
// journald's <3> priority at byte 0, matching writeAlertOf.
func TestServiceSettleDiffWritesErrorPriorityToAlertOutput(t *testing.T) {
	fx := loadServiceSettleFixture(t)
	bubble.Test(t, func(t *testing.T) {
		r := startServiceEdgeInBubble(t, fx, true, func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"code":400}}`))
		}, nil, nil)

		r.postSettle(t, fx.body)
		synctest.Wait()
		r.cancel()
		if err := <-r.done; err != nil {
			t.Fatalf("service stop error: %v", err)
		}

		want := "<3>fastpath.settle_differs authorization_id=" + fx.authID + " what=refused python=400 members=-"
		if got := r.alerts.lines(); len(got) != 1 || got[0] != want {
			t.Fatalf("alertOutput=%v, want [%q]", got, want)
		}
		for _, line := range r.logs.lines {
			if strings.Contains(line, "fastpath.settle_differs") {
				t.Fatalf("diff line went to normal log instead of alertOutput: %q", line)
			}
		}
	})
}

// TestServiceHeartbeatDiffWritesErrorPriorityAndDrainsLastTotals: the service
// wires Heartbeats.LogDiff to alertOutput with <3> priority at byte 0 and calls
// WaitHeartbeats at shutdown to write last=1 totals.
func TestServiceHeartbeatDiffWritesErrorPriorityAndDrainsLastTotals(t *testing.T) {
	fx := loadServiceSettleFixture(t)
	// Re-sign the policy with fastpath_edge_heartbeats present and
	// stage_d.heartbeat_enabled=false so the edge compares and refuses 503
	// heartbeats_disabled without needing a boot row read.
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	b64url := base64.RawURLEncoding.EncodeToString
	var envPub struct {
		Body string `json:"body"`
	}
	if err := json.Unmarshal(fx.policyPub, &envPub); err != nil {
		t.Fatal(err)
	}
	rawPol, err := base64.StdEncoding.DecodeString(envPub.Body)
	if err != nil {
		t.Fatal(err)
	}
	var pol routingsnapshot.EdgePolicy
	if err := json.Unmarshal(rawPol, &pol); err != nil {
		t.Fatal(err)
	}
	pol.FastpathEdgeHeartbeats = &routingsnapshot.EdgeHeartbeats{}
	polRaw, err := json.Marshal(pol)
	if err != nil {
		t.Fatal(err)
	}
	polTree, err := pyjson.Decode(polRaw)
	if err != nil {
		t.Fatal(err)
	}
	polBody, err := pyjson.Canonical(polTree)
	if err != nil {
		t.Fatal(err)
	}
	polSum := sha256.Sum256(polBody)
	polHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, fx.kid, routingsnapshot.PolicyTyp)
	polClaims, err := json.Marshal(routingsnapshot.PolicyClaims{
		Aud: edge.SnapshotAudience, Iss: edge.SnapshotIssuer, IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter,
		Plane: pol.Plane, SHA256: hex.EncodeToString(polSum[:]), Size: int64(len(polBody)), V: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	polSigning := b64url([]byte(polHdr)) + "." + b64url(polClaims)
	polManifest := polSigning + "." + b64url(ed25519.Sign(priv, []byte(polSigning)))
	fx.policyPub = []byte(fmt.Sprintf(`{"body":%q,"kind":"tr-edge-policy-publication","manifest":%q,"v":1}`,
		base64.StdEncoding.EncodeToString(polBody), polManifest))
	// Re-sign snapshot with the same key.
	var snapEnv struct {
		Body      string `json:"body"`
		RefreshAt int64  `json:"refresh_at"`
	}
	if err := json.Unmarshal(fx.snapshotPub, &snapEnv); err != nil {
		t.Fatal(err)
	}
	snapBody, err := base64.StdEncoding.DecodeString(snapEnv.Body)
	if err != nil {
		t.Fatal(err)
	}
	snapSum := sha256.Sum256(snapBody)
	snapHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, fx.kid, routingsnapshot.Typ)
	snapClaims, err := json.Marshal(routingsnapshot.Claims{
		Aud: edge.SnapshotAudience, CompiledAt: fx.now - 60, Iss: edge.SnapshotIssuer,
		NotAfter: fx.now - 60 + 3600, Plane: pol.Plane, SHA256: hex.EncodeToString(snapSum[:]),
		Size: int64(len(snapBody)), SourceRevision: "test-rev", V: 3,
	})
	if err != nil {
		t.Fatal(err)
	}
	snapSigning := b64url([]byte(snapHdr)) + "." + b64url(snapClaims)
	snapManifest := snapSigning + "." + b64url(ed25519.Sign(priv, []byte(snapSigning)))
	fx.snapshotPub, err = json.Marshal(map[string]any{
		"v": 1, "kind": "tr-routing-snapshot-publication", "manifest": snapManifest,
		"body": snapEnv.Body, "refresh_at": snapEnv.RefreshAt,
	})
	if err != nil {
		t.Fatal(err)
	}
	fx.pubKeyBase64 = b64url(pub)

	const hbTotalPrefix = "fastpath edge heartbeats total: metric=edge_heartbeats "
	bubble.Test(t, func(t *testing.T) {
		r := startServiceEdgeInBubble(t, fx, true, func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"accepted":true,"seq":1,"expires_at_ms":1791979500000,"cap_micro":1000,"running_micro":100}`))
		}, nil, nil)

		hbBody := `{"authorization_id":"` + fx.authID + `","seq":1,"started_at_ms":1791979200000,` +
			`"selected_endpoint_id":"openai/gpt-made-up@openai/prepaid","usage":{"input_tokens":10,"output_tokens":5},` +
			`"elapsed_ms":100,"stream":true}`
		req, err := http.NewRequest(http.MethodPost, "http://"+r.edgeLn.Addr().String()+"/internal/gateway/heartbeat", strings.NewReader(hbBody))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(edge.TokenHeader, "token-1")
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Cloud-Trace-Context", "0123456789abcdef0123456789abcdef/1;o=1")
		resp, err := r.client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.ReadAll(resp.Body)
		resp.Body.Close()
		synctest.Wait()

		r.cancel()
		if err := <-r.done; err != nil {
			t.Fatalf("service stop error: %v", err)
		}

		want := "<3>fastpath.heartbeat_differs authorization_id=" + fx.authID +
			" seq=1 what=refuse_vs_accept edge_status=503 edge_reason=heartbeats_disabled " +
			"python_status=200 python_reason=accepted trace=0123456789abcdef0123456789abcdef"
		if got := r.alerts.lines(); len(got) != 1 || got[0] != want {
			t.Fatalf("alertOutput=%v, want [%q]", got, want)
		}
		for _, line := range r.logs.lines {
			if strings.Contains(line, "fastpath.heartbeat_differs") {
				t.Fatalf("heartbeat diff line went to normal log instead of alertOutput: %q", line)
			}
		}
		totals := r.logs.with(hbTotalPrefix)
		if len(totals) != 1 || !strings.Contains(totals[0], " last=1 ") ||
			!strings.Contains(totals[0], `totals={"arrived":1,"differs":1}`) {
			t.Fatalf("heartbeat totals=%v", totals)
		}
	})
}

type steppedSharedOutput struct {
	stepping atomic.Bool
	entering chan string
	proceed  chan struct{}
	mu       sync.Mutex
	lines    []string
}

func newSteppedSharedOutput() *steppedSharedOutput {
	return &steppedSharedOutput{
		entering: make(chan string),
		proceed:  make(chan struct{}),
	}
}

func (w *steppedSharedOutput) arm() { w.stepping.Store(true) }

func (w *steppedSharedOutput) Write(p []byte) (int, error) {
	line := strings.TrimRight(string(p), "\n")
	if w.stepping.Load() {
		w.entering <- line
		<-w.proceed
	}
	w.mu.Lock()
	w.lines = append(w.lines, line)
	w.mu.Unlock()
	return len(p), nil
}

func (w *steppedSharedOutput) snapshot() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]string(nil), w.lines...)
}

// TestServiceShutdownHeartbeatOrderAndZeroDrainBudget holds Part 2 Decisions 1
// and 2 through the service's real shutdown path (WaitSettles, WaitHeartbeats,
// FlushPasses): on one shared stepped sink, heartbeat last=1 always follows
// every heartbeat diff line; and with Stopping == FailStop (settleDrainBound ==
// 0, so drainCtx is already ended), a healthy sink still receives both the
// final heartbeat period and last=1 totals lines and the final settle totals.
func TestServiceShutdownHeartbeatOrderAndZeroDrainBudget(t *testing.T) {
	fx := loadServiceSettleFixture(t)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	b64url := base64.RawURLEncoding.EncodeToString
	var envPub struct {
		Body string `json:"body"`
	}
	if err := json.Unmarshal(fx.policyPub, &envPub); err != nil {
		t.Fatal(err)
	}
	rawPol, err := base64.StdEncoding.DecodeString(envPub.Body)
	if err != nil {
		t.Fatal(err)
	}
	var pol routingsnapshot.EdgePolicy
	if err := json.Unmarshal(rawPol, &pol); err != nil {
		t.Fatal(err)
	}
	pol.FastpathEdgeHeartbeats = &routingsnapshot.EdgeHeartbeats{}
	polRaw, err := json.Marshal(pol)
	if err != nil {
		t.Fatal(err)
	}
	polTree, err := pyjson.Decode(polRaw)
	if err != nil {
		t.Fatal(err)
	}
	polBody, err := pyjson.Canonical(polTree)
	if err != nil {
		t.Fatal(err)
	}
	polSum := sha256.Sum256(polBody)
	polHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, fx.kid, routingsnapshot.PolicyTyp)
	polClaims, err := json.Marshal(routingsnapshot.PolicyClaims{
		Aud: edge.SnapshotAudience, Iss: edge.SnapshotIssuer, IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter,
		Plane: pol.Plane, SHA256: hex.EncodeToString(polSum[:]), Size: int64(len(polBody)), V: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	polSigning := b64url([]byte(polHdr)) + "." + b64url(polClaims)
	polManifest := polSigning + "." + b64url(ed25519.Sign(priv, []byte(polSigning)))
	fx.policyPub = []byte(fmt.Sprintf(`{"body":%q,"kind":"tr-edge-policy-publication","manifest":%q,"v":1}`,
		base64.StdEncoding.EncodeToString(polBody), polManifest))

	var snapEnv struct {
		Body      string `json:"body"`
		RefreshAt int64  `json:"refresh_at"`
	}
	if err := json.Unmarshal(fx.snapshotPub, &snapEnv); err != nil {
		t.Fatal(err)
	}
	snapBody, err := base64.StdEncoding.DecodeString(snapEnv.Body)
	if err != nil {
		t.Fatal(err)
	}
	snapSum := sha256.Sum256(snapBody)
	snapHdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, fx.kid, routingsnapshot.Typ)
	snapClaims, err := json.Marshal(routingsnapshot.Claims{
		Aud: edge.SnapshotAudience, CompiledAt: fx.now - 60, Iss: edge.SnapshotIssuer,
		NotAfter: fx.now - 60 + 3600, Plane: pol.Plane, SHA256: hex.EncodeToString(snapSum[:]),
		Size: int64(len(snapBody)), SourceRevision: "test-rev", V: 3,
	})
	if err != nil {
		t.Fatal(err)
	}
	snapSigning := b64url([]byte(snapHdr)) + "." + b64url(snapClaims)
	snapManifest := snapSigning + "." + b64url(ed25519.Sign(priv, []byte(snapSigning)))
	fx.snapshotPub, err = json.Marshal(map[string]any{
		"v": 1, "kind": "tr-routing-snapshot-publication", "manifest": snapManifest,
		"body": snapEnv.Body, "refresh_at": snapEnv.RefreshAt,
	})
	if err != nil {
		t.Fatal(err)
	}
	fx.pubKeyBase64 = b64url(pub)

	runCase := func(t *testing.T, stopping time.Duration, portBase int) {
		bubble.Test(t, func(t *testing.T) {
			sink := newSteppedSharedOutput()
			var failStopExited, stopped atomic.Bool

			savedAlerts := alertOutput
			alertOutput = sink
			t.Cleanup(func() { alertOutput = savedAlerts })

			rows := &serviceSettleRows{by: map[string]store.SettleRow{fx.row.AuthorizationID: fx.row}}
			records := &serviceSettleRecords{}
			admitter := &serviceSettleAdmitter{
				dispFn: func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
					return frontdoor.DispositionAnswer{
						Status: frontdoor.Settled, Outcome: "settled",
						Cost: fx.charge, CostKnown: true, Digest: fx.otherDigest,
					}
				},
			}

			polReady, snapReady := make(chan struct{}), make(chan struct{})
			var polOnce, snapOnce sync.Once
			upLn := newServicePipeListener(portBase)
			upSrv := &httptest.Server{
				Listener: upLn,
				Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					switch {
					case r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/edge-policy":
						w.Header().Set("Content-Type", "application/json")
						_, _ = w.Write(fx.policyPub)
						polOnce.Do(func() { close(polReady) })
					case r.Method == http.MethodGet && r.URL.Path == "/internal/fastpath/routing-snapshot":
						w.Header().Set("Content-Type", "application/json")
						_, _ = w.Write(fx.snapshotPub)
						snapOnce.Do(func() { close(snapReady) })
					case r.URL.Path == "/internal/gateway/heartbeat":
						w.Header().Set("Content-Type", "application/json")
						_, _ = w.Write([]byte(`{"accepted":true,"seq":1,"expires_at_ms":1791979500000,"cap_micro":1000,"running_micro":100}`))
					default:
						w.WriteHeader(http.StatusBadRequest)
						_, _ = w.Write([]byte(`{"error":{"code":400}}`))
					}
				})},
			}
			upSrv.Start()
			t.Cleanup(upSrv.Close)

			upTr := &http.Transport{DisableCompression: true, DialContext: upLn.dial}
			t.Cleanup(upTr.CloseIdleConnections)

			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				c.Transport = upTr
				c.Logf = func(format string, args ...any) {
					_, _ = fmt.Fprintf(sink, format+"\n", args...)
				}
				c.ShadowEvery = time.Minute
				c.Snapshot.Interval = time.Hour
				c.Policy.Interval = time.Hour
				if c.Settles != nil {
					c.Settles.Rows = rows
					c.Settles.Records = records
				}
				if c.Heartbeats != nil {
					c.Heartbeats.Rows = rows
				}
				return oldNew(c)
			}

			edgeLn := newServicePipeListener(portBase + 1)
			cfg := Defaults()
			cfg.Stopping = stopping
			cfg.Edge = EdgeConfig{
				Address:           edgeLn.Addr().String(),
				Listener:          edgeLn,
				Upstream:          upSrv.URL,
				Token:             "token-1",
				SnapshotURL:       upSrv.URL + "/internal/fastpath/routing-snapshot",
				PolicyURL:         upSrv.URL + "/internal/fastpath/edge-policy",
				SnapshotKid:       fx.kid,
				SnapshotPublicKey: fx.pubKeyBase64,
				SnapshotPlane:     "gcp/us-central1",
			}
			cfg.edgeClock = func() time.Time { return time.Unix(fx.now, 0).UTC() }
			cfg.Exit = func(int) {
				if !stopped.Load() {
					failStopExited.Store(true)
				}
			}

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			started := make(chan *parts, 1)
			done := make(chan error, 1)
			go func() {
				done <- lifecycle(ctx, func(p *parts) {
					p.failStop = FailStop
					p.exit = cfg.Exit
					p.admitter.Bind(admitter)
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(ctx, err)
					}
					started <- p
				})
			}()
			p := <-started
			<-p.armed
			<-polReady
			<-snapReady
			synctest.Wait()

			clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			// Step every line written to the shared sink from here on.
			sink.arm()

			hbBody := `{"authorization_id":"` + fx.authID + `","seq":1,"started_at_ms":1791979200000,` +
				`"selected_endpoint_id":"openai/gpt-made-up@openai/prepaid","usage":{"input_tokens":10,"output_tokens":5},` +
				`"elapsed_ms":100,"stream":true}`
			sendHB := func() {
				req, err := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/heartbeat", strings.NewReader(hbBody))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(edge.TokenHeader, "token-1")
				req.Header.Set("Content-Type", "application/json")
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				resp.Body.Close()
			}

			// Send 2 differing heartbeats: diff #1 pauses in the stepped sink while
			// diff #2 queues behind it.
			sendHB()
			firstLine := <-sink.entering
			if !strings.HasPrefix(firstLine, "<3>fastpath.heartbeat_differs ") {
				t.Fatalf("first stepped line = %q, want heartbeat_differs", firstLine)
			}
			sendHB()
			synctest.Wait()

			// Begin shutdown while diff #1 is still paused in the stepped sink.
			cancel()

			// Step every remaining write on the shared sink until service shutdown finishes.
			var stopErr error
			sink.proceed <- struct{}{}
		drainLoop:
			for {
				select {
				case <-sink.entering:
					sink.proceed <- struct{}{}
				case stopErr = <-done:
					break drainLoop
				}
			}
			stopped.Store(true)

			if stopErr != nil {
				t.Fatalf("service stop err = %v, want nil", stopErr)
			}
			if failStopExited.Load() {
				t.Fatal("FailStop unexpectedly fired on a healthy stepped sink")
			}

			lines := sink.snapshot()
			hbDiffIdx := -1
			hbPeriodIdx := -1
			hbTotalIdx := -1
			sawSettleTotals := false
			for i, l := range lines {
				if strings.HasPrefix(l, "<3>fastpath.heartbeat_differs ") {
					hbDiffIdx = i
				}
				if strings.HasPrefix(l, "fastpath edge heartbeats: ") {
					hbPeriodIdx = i
				}
				if strings.HasPrefix(l, "fastpath edge heartbeats total: metric=edge_heartbeats ") && strings.Contains(l, " last=1 ") {
					hbTotalIdx = i
				}
				if strings.HasPrefix(l, "fastpath edge settles total: metric=edge_settles ") && strings.Contains(l, " last=1 ") {
					sawSettleTotals = true
				}
			}
			if !sawSettleTotals {
				t.Fatalf("missing settle last=1 totals in %v", lines)
			}
			if hbPeriodIdx < 0 || hbTotalIdx < 0 {
				t.Fatalf("missing heartbeat final period (%d) or last=1 totals (%d) in %v", hbPeriodIdx, hbTotalIdx, lines)
			}
			if hbDiffIdx < 0 || hbDiffIdx >= hbPeriodIdx || hbPeriodIdx >= hbTotalIdx {
				t.Fatalf("heartbeat shutdown order wrong (diff=%d period=%d total=%d) in %v",
					hbDiffIdx, hbPeriodIdx, hbTotalIdx, lines)
			}
			if !strings.Contains(lines[hbTotalIdx], `totals={"arrived":2,"differs":2}`) {
				t.Fatalf("heartbeat last=1 totals missing whole counts: %q", lines[hbTotalIdx])
			}
		})
	}

	t.Run("default_stopping_orders_last_1_after_diffs", func(t *testing.T) {
		runCase(t, Defaults().Stopping, 19111)
	})

	t.Run("stopping_equals_failstop_zero_drain_budget_still_writes_final_totals", func(t *testing.T) {
		if got := settleDrainBound(FailStop, FailStop); got != 0 {
			t.Fatalf("settleDrainBound(FailStop, FailStop) = %v, want 0", got)
		}
		runCase(t, FailStop, 19113)
	})
}

type serviceHeldFinalWriteConn struct {
	net.Conn
	delay          time.Duration
	preFinalWrites *atomic.Int32
	heldCount      *atomic.Int32
}

func (c *serviceHeldFinalWriteConn) Write(p []byte) (int, error) {
	if bytes.HasSuffix(p, []byte("0\r\n\r\n")) {
		c.heldCount.Add(1)
		time.Sleep(c.delay)
	} else {
		c.preFinalWrites.Add(1)
	}
	return c.Conn.Write(p)
}

func TestServiceEdgeTransportTimesFinalFlushAndDisablesHTTP2(t *testing.T) {
	t.Run("held_final_flush_lands_in_added_not_python", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upLn := newServicePipeListener(19121)
			upSrv := &httptest.Server{
				Listener: upLn,
				Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					time.Sleep(20 * time.Millisecond)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				})},
			}
			upSrv.Start()
			t.Cleanup(upSrv.Close)

			var preFinalWrites, heldCount atomic.Int32
			edgeLn := newServicePipeListener(19122)
			cfg := Defaults()
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: upSrv.URL,
				Token:    "token-1",
			}
			cfg.edgeDial = func(ctx context.Context, network, addr string) (net.Conn, error) {
				c, err := upLn.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &serviceHeldFinalWriteConn{
					Conn:           c,
					delay:          80 * time.Millisecond,
					preFinalWrites: &preFinalWrites,
					heldCount:      &heldCount,
				}, nil
			}
			made := make(chan *edge.Edge, 1)
			cfg.edgeMade = func(e *edge.Edge) { made <- e }

			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				c.Logf = func(string, ...any) {}
				return oldNew(c)
			}

			ctx, cancel := context.WithCancel(context.Background())
			started := make(chan *parts, 1)
			done := make(chan error, 1)
			go func() {
				done <- lifecycle(ctx, func(p *parts) {
					p.failStop = FailStop
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(ctx, err)
					}
					started <- p
				})
			}()
			t.Cleanup(func() {
				cancel()
				<-done
			})
			p := <-started
			<-p.armed
			e := <-made
			synctest.Wait()

			clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			// Send a body over 4 KB chunked so earlier bytes flush before
			// WroteRequest and the terminating 0\r\n\r\n flushes after it.
			largeBody := `{"pad":"` + strings.Repeat("a", 5000) + `"}`
			for _, path := range []string{"/internal/gateway/settle", "/internal/gateway/heartbeat"} {
				req, err := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+path,
					io.NopCloser(strings.NewReader(largeBody)))
				if err != nil {
					t.Fatal(err)
				}
				req.ContentLength = -1
				req.Header.Set(edge.TokenHeader, "token-1")
				req.Header.Set("Content-Type", "application/json")
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
			}
			synctest.Wait()

			if preFinalWrites.Load() < 2 || heldCount.Load() != 2 {
				t.Fatalf("writes before final=%d held final=%d, want >=2 and 2",
					preFinalWrites.Load(), heldCount.Load())
			}
			if c := e.SettlePassCounts(); c.Passes != 1 || c.Added["le_100ms"] != 1 || c.Added["le_5ms"] != 0 {
				t.Fatalf("settle counts with held final flush: %+v, want le_100ms=1", c)
			}
			if c := e.HeartbeatPassCounts(); c.Passes != 1 || c.Added["le_100ms"] != 1 || c.Added["le_5ms"] != 0 {
				t.Fatalf("heartbeat counts with held final flush: %+v, want le_100ms=1", c)
			}
		})
	})

	t.Run("default_service_transport_disables_http2", func(t *testing.T) {
		offeredCh := make(chan []string, 1)
		srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
		}))
		srv.EnableHTTP2 = true
		srv.Config.ErrorLog = log.New(io.Discard, "", 0)
		srv.TLS = &tls.Config{
			GetConfigForClient: func(hello *tls.ClientHelloInfo) (*tls.Config, error) {
				select {
				case offeredCh <- slices.Clone(hello.SupportedProtos):
				default:
				}
				return nil, errors.New("stop after ClientHello")
			},
		}
		srv.StartTLS()
		defer srv.Close()

		edgeLn, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		captured := make(chan *http.Transport, 1)
		oldNew := newEdge
		t.Cleanup(func() { newEdge = oldNew })
		newEdge = func(c edge.Config) (*edge.Edge, error) {
			tr, ok := c.Transport.(*http.Transport)
			if !ok {
				return nil, fmt.Errorf("service edge transport is %T, want *http.Transport", c.Transport)
			}
			captured <- tr
			return nil, errors.New("stop after capturing transport")
		}

		cfg := Defaults()
		cfg.Edge = EdgeConfig{
			Address:  edgeLn.Addr().String(),
			Listener: edgeLn,
			Upstream: srv.URL,
			Token:    "token-1",
		}
		p := &parts{}
		_ = p.edge(cfg, &store.Store{})

		tr := <-captured
		defer tr.CloseIdleConnections()
		req, err := http.NewRequest(http.MethodGet, srv.URL, nil)
		if err != nil {
			t.Fatal(err)
		}
		resp, err := tr.RoundTrip(req)
		if err == nil {
			_ = resp.Body.Close()
		}
		select {
		case offered := <-offeredCh:
			if slices.Contains(offered, "h2") {
				t.Fatalf("service edge transport offered h2 in TLS ALPN: %v", offered)
			}
		default:
			t.Fatalf("TLS server saw no ClientHello (RoundTrip err=%v)", err)
		}
		if tr.TLSNextProto["h2"] != nil {
			t.Fatalf("service edge transport registered h2 in TLSNextProto after RoundTrip")
		}
	})
}

func TestServiceEdgeWritesAllZeroStartLinesBeforeServingAndOnEarlyCancel(t *testing.T) {
	const (
		authTotalPrefix   = "fastpath edge pass total: "
		settleTotalPrefix = "fastpath edge settle pass total: "
		hbTotalPrefix     = "fastpath edge heartbeat pass total: "
	)
	zeroTotals := `{"passes":0,"aborted":0,"cut":0,"added":{"le_5ms":0,"le_10ms":0,"le_25ms":0,"le_50ms":0,` +
		`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{}}`

	t.Run("queued_settle_with_refused_dial_waits_for_all_zero_start_lines", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var clockMu sync.Mutex
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			now := startedAt
			getClock := func() time.Time {
				clockMu.Lock()
				defer clockMu.Unlock()
				return now
			}
			setClock := func(ts time.Time) {
				clockMu.Lock()
				now = ts
				clockMu.Unlock()
			}

			prefixes := []string{authTotalPrefix, settleTotalPrefix, hbTotalPrefix}
			entered := make([]chan struct{}, len(prefixes))
			release := make([]chan struct{}, len(prefixes))
			unblock := make([]func(), len(prefixes))
			blockOnce := make([]sync.Once, len(prefixes))
			for i := range prefixes {
				entered[i] = make(chan struct{})
				release[i] = make(chan struct{})
				ch := release[i]
				unblock[i] = sync.OnceFunc(func() { close(ch) })
			}
			unblockAll := func() {
				for _, fn := range unblock {
					fn()
				}
			}
			defer unblockAll()

			var logMu sync.Mutex
			var lines []string
			logf := func(format string, args ...any) {
				line := fmt.Sprintf(format, args...)
				for i, prefix := range prefixes {
					if strings.HasPrefix(line, prefix) && strings.Contains(line, " last=0 ") {
						blockOnce[i].Do(func() {
							close(entered[i])
							<-release[i]
						})
						break
					}
				}
				logMu.Lock()
				lines = append(lines, line)
				logMu.Unlock()
			}
			linesWith := func(prefix string) []string {
				logMu.Lock()
				defer logMu.Unlock()
				var out []string
				for _, l := range lines {
					if strings.HasPrefix(l, prefix) {
						out = append(out, l)
					}
				}
				return out
			}

			edgeLn := newServicePipeListener(19131)
			cfg := Defaults()
			// Leave SnapshotURL and PolicyURL empty so Settles and Heartbeats
			// configs are both nil.
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = getClock
			cfg.edgeDial = func(context.Context, string, string) (net.Conn, error) {
				return nil, errors.New("connection refused")
			}
			made := make(chan *edge.Edge, 1)
			cfg.edgeMade = func(e *edge.Edge) { made <- e }

			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				if c.Settles != nil || c.Heartbeats != nil {
					return nil, errors.New("expected nil Settles and Heartbeats configs")
				}
				c.Logf = logf
				return oldNew(c)
			}

			ctx, cancel := context.WithCancel(context.Background())
			started := make(chan *parts, 1)
			done := make(chan struct{})
			var runErr error
			go func() {
				defer close(done)
				runErr = lifecycle(ctx, func(p *parts) {
					p.failStop = FailStop
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(ctx, err)
					}
					started <- p
				})
			}()
			t.Cleanup(func() {
				unblockAll()
				cancel()
				_ = edgeLn.Close()
				<-done
			})

			p := <-started
			<-p.armed
			e := <-made
			<-entered[0]

			// Queue a settle request on edgeLn while the start lines are still
			// blocked. Release each timer's start write one by one and verify
			// the server does not accept or serve until the last is written.
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}
			settleStatus := make(chan int, 1)
			settleErr := make(chan error, 1)
			reqDone := make(chan struct{})
			go func() {
				defer close(reqDone)
				req, err := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/settle",
					strings.NewReader(`{}`))
				if err != nil {
					settleErr <- err
					return
				}
				req.Header.Set(edge.TokenHeader, "token-1")
				resp, err := client.Do(req)
				if err != nil {
					settleErr <- err
					return
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				settleStatus <- resp.StatusCode
			}()
			t.Cleanup(func() {
				_ = edgeLn.Close()
				<-reqDone
			})

			var releasedAt time.Time
			for i, prefix := range prefixes {
				<-entered[i]
				synctest.Wait()
				if n := edgeLn.accepts.Load(); n != 0 {
					t.Fatalf("edge listener accepted %d times while %q start write was still blocked", n, prefix)
				}
				select {
				case code := <-settleStatus:
					t.Fatalf("queued settle completed with status %d while %q start write was still blocked", code, prefix)
				case err := <-settleErr:
					t.Fatalf("queued settle errored while %q start write was still blocked: %v", prefix, err)
				default:
				}
				if c := e.SettlePassCounts(); c.Passes != 0 {
					t.Fatalf("settle pass ran while %q start write was still blocked: %+v", prefix, c)
				}
				if i == len(prefixes)-1 {
					setClock(time.UnixMilli(1_788_307_141_000).UTC())
					releasedAt = time.Now()
				}
				unblock[i]()
			}

			select {
			case code := <-settleStatus:
				if code != http.StatusBadGateway {
					t.Fatalf("queued settle status = %d, want 502", code)
				}
			case err := <-settleErr:
				t.Fatalf("queued settle error: %v", err)
			}
			<-reqDone
			if waited := time.Since(releasedAt); waited != 0 {
				t.Fatalf("serving waited %v after releasing final start write, want 0", waited)
			}

			setClock(time.UnixMilli(1_788_307_142_000).UTC())
			cancel()
			<-done
			if runErr != nil {
				t.Fatalf("service lifecycle error = %v, want nil", runErr)
			}

			for _, prefix := range prefixes {
				got := linesWith(prefix)
				if len(got) != 2 {
					t.Fatalf("%q lines = %v, want start and final lines", prefix, got)
				}
				if !strings.Contains(got[0], "started_ms=1788307140000 last=0 at_ms=1788307140000 totals="+zeroTotals) {
					t.Fatalf("%q start line = %s, want all-zero start line at 1788307140000", prefix, got[0])
				}
				if !strings.Contains(got[1], " last=1 ") {
					t.Fatalf("%q final line = %s, want last=1", prefix, got[1])
				}
			}
			settleLines := linesWith(settleTotalPrefix)
			if !strings.Contains(settleLines[1], `"passes":1,"aborted":0,"cut":1,`) ||
				!strings.Contains(settleLines[1], `"status":{"none":1}}`) {
				t.Fatalf("settle final line = %s, want passes=1 cut=1 status none=1", settleLines[1])
			}
		})
	})

	t.Run("cancelled_before_start_still_writes_all_zero_start_lines_without_serving", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			var logMu sync.Mutex
			var lines []string
			logf := func(format string, args ...any) {
				logMu.Lock()
				lines = append(lines, fmt.Sprintf(format, args...))
				logMu.Unlock()
			}
			linesWith := func(prefix string) []string {
				logMu.Lock()
				defer logMu.Unlock()
				var out []string
				for _, l := range lines {
					if strings.HasPrefix(l, prefix) {
						out = append(out, l)
					}
				}
				return out
			}

			edgeLn := newServicePipeListener(19132)
			cfg := Defaults()
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }

			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				if c.Settles != nil || c.Heartbeats != nil {
					return nil, errors.New("expected nil Settles and Heartbeats configs")
				}
				c.Logf = logf
				return oldNew(c)
			}

			// Queue a settle request before lifecycle starts so any Accept
			// call on edgeLn is observed.
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}
			settleStatus := make(chan int, 1)
			settleErr := make(chan error, 1)
			reqDone := make(chan struct{})
			go func() {
				defer close(reqDone)
				req, err := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/settle",
					strings.NewReader(`{}`))
				if err != nil {
					settleErr <- err
					return
				}
				req.Header.Set(edge.TokenHeader, "token-1")
				resp, err := client.Do(req)
				if err != nil {
					settleErr <- err
					return
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				settleStatus <- resp.StatusCode
			}()
			t.Cleanup(func() {
				_ = edgeLn.Close()
				<-reqDone
			})
			synctest.Wait()

			// Cancel the lifecycle context before p.edge starts its workers.
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			err := lifecycle(ctx, func(p *parts) {
				p.failStop = FailStop
				if err := p.edge(cfg, &store.Store{}); err != nil {
					p.startFailed(ctx, err)
				}
			})
			if err != nil {
				t.Fatalf("cancelled lifecycle error = %v, want nil", err)
			}
			<-reqDone
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times on early cancel, want 0", n)
			}
			select {
			case code := <-settleStatus:
				t.Fatalf("queued settle was served with status %d on early cancel", code)
			case reqErr := <-settleErr:
				if !errors.Is(reqErr, net.ErrClosed) {
					t.Fatalf("queued settle error = %v, want net.ErrClosed", reqErr)
				}
			}

			for _, prefix := range []string{authTotalPrefix, settleTotalPrefix, hbTotalPrefix} {
				got := linesWith(prefix)
				if len(got) != 2 {
					t.Fatalf("%q lines on early cancel = %v, want start and final lines", prefix, got)
				}
				if !strings.Contains(got[0], "started_ms=1788307140000 last=0 at_ms=1788307140000 totals="+zeroTotals) {
					t.Fatalf("%q start line on early cancel = %s, want all-zero start line", prefix, got[0])
				}
				if !strings.Contains(got[1], "started_ms=1788307140000 last=1 at_ms=1788307140000 totals="+zeroTotals) {
					t.Fatalf("%q final line on early cancel = %s, want all-zero last=1 line", prefix, got[1])
				}
			}
		})
	})

	// A start line whose write never returns holds the edge from serving, so
	// it fails the process under StartStall. The edge's lines go to the
	// process's standard error, as the exit's own line does, so the write is
	// held there: once it stops draining, nothing written to it returns, and
	// the exit FailStop arms still comes, failStopLogWait after it.
	t.Run("a_start_line_write_that_never_returns_fails_the_process", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			edgeLn := newServicePipeListener(19134)
			cfg := Defaults()
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			exited := make(chan int, 2)
			cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond,
				300*time.Millisecond

			done := make(chan error, 1)
			finished := make(chan struct{})
			started := make(chan *parts, 1)
			began := time.Now()
			go func() {
				defer close(finished)
				done <- lifecycle(context.Background(), func(p *parts) {
					p.exit, p.failStop = cfg.Exit, cfg.failStop
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(p.caller, err)
					}
					started <- p
				})
			}()
			t.Cleanup(func() {
				stderr.open()
				_ = edgeLn.Close()
				<-finished
			})
			p := <-started
			failed := func() error {
				p.mu.Lock()
				defer p.mu.Unlock()
				return p.err
			}

			time.Sleep(300*time.Millisecond - 1)
			synctest.Wait()
			if err := failed(); err != nil {
				t.Fatalf("failed after %v, before its StartStall: %v", time.Since(began), err)
			}
			time.Sleep(1)
			synctest.Wait()
			if err := failed(); !errors.Is(err, ErrStartStalled) {
				t.Fatalf("after its StartStall, the process's failure is %v, want ErrStartStalled", err)
			}
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}

			const exitAt = 400*time.Millisecond + failStopLogWait
			time.Sleep(exitAt - time.Since(began) - 1)
			synctest.Wait()
			select {
			case code := <-exited:
				t.Fatalf("exited early with %d after %v, want %v", code, time.Since(began), exitAt)
			default:
			}
			time.Sleep(1)
			synctest.Wait()
			select {
			case code := <-exited:
				if code != 1 || time.Since(began) != exitAt {
					t.Fatalf("exited with %d after %v, want 1 after %v", code, time.Since(began), exitAt)
				}
			default:
				t.Fatal("the process did not exit while its standard error did not drain")
			}
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times before its start lines were written", n)
			}
			stderr.open()
			synctest.Wait()
			select {
			case err := <-done:
				if !errors.Is(err, ErrStartStalled) {
					t.Fatalf("a start line that never returned: %v, want ErrStartStalled", err)
				}
			default:
				t.Fatal("the process did not finish after its standard error drained")
			}
		})
	})

	// A process that systemd begins stopping stops waiting for its start
	// lines at once, and is not failed for one still being written, however
	// long the hand-off keeps its parts running.
	t.Run("leaving_while_a_start_line_is_written_does_not_fail_the_process", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			inStartWrite := make(chan struct{})
			var blockOnce sync.Once
			releaseStart := make(chan struct{})
			unblockStart := sync.OnceFunc(func() { close(releaseStart) })
			defer unblockStart()
			inHandoff := make(chan struct{})
			releaseHandoff := make(chan struct{})
			unblockHandoff := sync.OnceFunc(func() { close(releaseHandoff) })
			defer unblockHandoff()

			logf := func(format string, args ...any) {
				if strings.HasPrefix(fmt.Sprintf(format, args...), authTotalPrefix) {
					blockOnce.Do(func() {
						close(inStartWrite)
						<-releaseStart
					})
				}
			}
			edgeLn := newServicePipeListener(19135)
			cfg := Defaults()
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			exited := make(chan int, 2)
			cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond,
				300*time.Millisecond
			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				c.Logf = logf
				return oldNew(c)
			}

			ctx, cancel := context.WithCancel(context.Background())
			started := make(chan *parts, 1)
			done := make(chan struct{})
			var runErr error
			go func() {
				defer close(done)
				runErr = lifecycle(ctx, func(p *parts) {
					p.exit, p.failStop = cfg.Exit, cfg.failStop
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(ctx, err)
					}
					p.whenLeaving(func() {
						close(inHandoff)
						<-releaseHandoff
					})
					started <- p
				})
			}()
			t.Cleanup(func() {
				unblockStart()
				unblockHandoff()
				cancel()
				_ = edgeLn.Close()
				<-done
			})

			p := <-started
			<-p.armed
			<-inStartWrite
			time.Sleep(100 * time.Millisecond)
			cancel()
			<-inHandoff
			synctest.Wait()
			if p.ctx.Err() != nil {
				t.Fatalf("parts context ended before the hand-off finished: %v", p.ctx.Err())
			}
			select {
			case <-edgeLn.closed:
			default:
				t.Fatal("the edge still waited for its start lines once systemd began stopping it")
			}
			time.Sleep(time.Second)
			synctest.Wait()
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("a process leaving while a start line was written failed: %v", err)
			}
			select {
			case code := <-exited:
				t.Fatalf("a process leaving while a start line was written exited with %d", code)
			default:
			}
			unblockStart()
			unblockHandoff()
			<-done
			if runErr != nil {
				t.Fatalf("lifecycle = %v, want nil", runErr)
			}
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times while leaving", n)
			}
		})
	})

	t.Run("cancelled_during_handoff_before_start_lines_finish_never_accepts", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			inStartWrite := make(chan struct{})
			var blockOnce sync.Once
			releaseStart := make(chan struct{})
			unblockStart := sync.OnceFunc(func() { close(releaseStart) })
			defer unblockStart()

			inHandoff := make(chan struct{})
			releaseHandoff := make(chan struct{})
			unblockHandoff := sync.OnceFunc(func() { close(releaseHandoff) })
			defer unblockHandoff()

			var logMu sync.Mutex
			var lines []string
			logf := func(format string, args ...any) {
				line := fmt.Sprintf(format, args...)
				if strings.HasPrefix(line, authTotalPrefix) && strings.Contains(line, " last=0 ") {
					blockOnce.Do(func() {
						close(inStartWrite)
						<-releaseStart
					})
				}
				logMu.Lock()
				lines = append(lines, line)
				logMu.Unlock()
			}
			linesWith := func(prefix string) []string {
				logMu.Lock()
				defer logMu.Unlock()
				var out []string
				for _, l := range lines {
					if strings.HasPrefix(l, prefix) {
						out = append(out, l)
					}
				}
				return out
			}

			edgeLn := newServicePipeListener(19133)
			cfg := Defaults()
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			cfg.edgeDial = func(context.Context, string, string) (net.Conn, error) {
				return nil, errors.New("connection refused")
			}
			made := make(chan *edge.Edge, 1)
			cfg.edgeMade = func(e *edge.Edge) { made <- e }

			oldNew := newEdge
			t.Cleanup(func() { newEdge = oldNew })
			newEdge = func(c edge.Config) (*edge.Edge, error) {
				if c.Settles != nil || c.Heartbeats != nil {
					return nil, errors.New("expected nil Settles and Heartbeats configs")
				}
				c.Logf = logf
				return oldNew(c)
			}

			ctx, cancel := context.WithCancel(context.Background())
			started := make(chan *parts, 1)
			done := make(chan struct{})
			var runErr error
			go func() {
				defer close(done)
				runErr = lifecycle(ctx, func(p *parts) {
					p.failStop = FailStop
					if err := p.edge(cfg, &store.Store{}); err != nil {
						p.startFailed(ctx, err)
					}
					p.whenLeaving(func() {
						close(inHandoff)
						<-releaseHandoff
					})
					started <- p
				})
			}()
			t.Cleanup(func() {
				unblockStart()
				unblockHandoff()
				cancel()
				_ = edgeLn.Close()
				<-done
			})

			p := <-started
			<-p.armed
			e := <-made
			<-inStartWrite

			// Queue a settle request while the start write is blocked.
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgeLn.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}
			settleStatus := make(chan int, 1)
			settleErr := make(chan error, 1)
			reqDone := make(chan struct{})
			go func() {
				defer close(reqDone)
				req, err := http.NewRequest(http.MethodPost, "http://"+edgeLn.Addr().String()+"/internal/gateway/settle",
					strings.NewReader(`{}`))
				if err != nil {
					settleErr <- err
					return
				}
				req.Header.Set(edge.TokenHeader, "token-1")
				resp, err := client.Do(req)
				if err != nil {
					settleErr <- err
					return
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				settleStatus <- resp.StatusCode
			}()
			t.Cleanup(func() {
				_ = edgeLn.Close()
				<-reqDone
			})
			synctest.Wait()

			// Cancel lifecycle's caller and wait until leaving handoff holds
			// p.ctx live while p.caller is already done.
			cancel()
			<-inHandoff
			if p.caller.Err() == nil {
				t.Fatal("lifecycle caller context is still live during handoff")
			}
			if p.ctx.Err() != nil {
				t.Fatalf("parts context ended before handoff finished: %v", p.ctx.Err())
			}

			// Release the blocked start write during handoff. The edge must not
			// call Serve or accept the queued settle.
			unblockStart()
			synctest.Wait()
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times after caller cancellation during handoff, want 0", n)
			}
			select {
			case code := <-settleStatus:
				t.Fatalf("queued settle was served with status %d after caller cancellation during handoff", code)
			case reqErr := <-settleErr:
				if !errors.Is(reqErr, net.ErrClosed) {
					t.Fatalf("queued settle error = %v, want net.ErrClosed", reqErr)
				}
			}
			<-reqDone
			if c := e.SettlePassCounts(); c.Passes != 0 {
				t.Fatalf("settle pass ran after caller cancellation during handoff: %+v", c)
			}

			unblockHandoff()
			<-done
			if runErr != nil {
				t.Fatalf("service lifecycle error = %v, want nil", runErr)
			}
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times in total, want 0", n)
			}

			for _, prefix := range []string{authTotalPrefix, settleTotalPrefix, hbTotalPrefix} {
				got := linesWith(prefix)
				if len(got) != 2 {
					t.Fatalf("%q lines = %v, want start and final lines", prefix, got)
				}
				if !strings.Contains(got[0], "started_ms=1788307140000 last=0 at_ms=1788307140000 totals="+zeroTotals) {
					t.Fatalf("%q start line = %s, want all-zero start line", prefix, got[0])
				}
				if !strings.Contains(got[1], "started_ms=1788307140000 last=1 at_ms=1788307140000 totals="+zeroTotals) {
					t.Fatalf("%q final line = %s, want all-zero last=1 line", prefix, got[1])
				}
			}
		})
	})
}

// stuckLog stands for a process's standard error that stops draining once
// a start line reaches it: that write and every one after it wait until it
// is opened.
type stuckLog struct {
	mu      sync.Mutex
	stuck   bool
	written int
	release chan struct{}
	opened  sync.Once
}

func (w *stuckLog) Write(b []byte) (int, error) {
	isTotal := strings.Contains(string(b), " pass total: ")
	w.mu.Lock()
	if isTotal {
		w.stuck = true
	}
	stuck := w.stuck
	w.mu.Unlock()
	if stuck {
		<-w.release
	}
	if isTotal {
		w.mu.Lock()
		w.written++
		w.mu.Unlock()
	}
	return len(b), nil
}

func (w *stuckLog) isStuck() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.stuck
}

func (w *stuckLog) writtenCount() int {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.written
}

func (w *stuckLog) open() { w.opened.Do(func() { close(w.release) }) }

// recordingRing is the ring's store for start-line ordering tests: it records
// each joined row, runs an optional hook on Join, and holds Members until its
// context ends so start stops cleanly once the join is checked.
type recordingRing struct {
	mu     sync.Mutex
	rows   map[string][]string
	joined chan string
	onJoin func(address string)
}

func (r *recordingRing) Join(_ context.Context, address string, roles []string) (int64, time.Time, error) {
	if r.onJoin != nil {
		r.onJoin(address)
	}
	r.mu.Lock()
	if r.rows == nil {
		r.rows = map[string][]string{}
	}
	r.rows[address] = slices.Clone(roles)
	r.mu.Unlock()
	if r.joined != nil {
		select {
		case r.joined <- address:
		default:
		}
	}
	return 1, time.Now(), nil
}

func (r *recordingRing) Heartbeat(context.Context, string, int64, string) (bool, time.Time, error) {
	return true, time.Now(), nil
}

func (r *recordingRing) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	<-ctx.Done()
	return nil, time.Time{}, ctx.Err()
}

func (r *recordingRing) hasRow(address string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	_, ok := r.rows[address]
	return ok
}

// TestStartWaitsForTheEdgesStartLinesBeforeJoiningTheRing: start waits for the
// edge's pass totals start lines before admission takes the node's ring row,
// a node with an edge that comes to its ring join only after a quarter of the
// parts' StartStall fails there, and the wait ends without joining or failing
// when systemd stops the process.
func TestStartWaitsForTheEdgesStartLinesBeforeJoiningTheRing(t *testing.T) {
	t.Run("start_line_write_that_never_returns_takes_no_ring_row_and_fails", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19136)
			edgeLn := newServicePipeListener(19137)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			// Making the edge takes 100 ms, so the parts' StartStall, armed
			// before it, ends 100 ms before the edge's own: the failure at
			// 1200 ms is the parts' watchdog's.
			cfg.edgeMade = func(*edge.Edge) { time.Sleep(100 * time.Millisecond) }
			exited := make(chan int, 2)
			cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond,
				1200*time.Millisecond

			done := make(chan error, 1)
			finished := make(chan struct{})
			started := make(chan *parts, 1)
			began := time.Now()
			go func() {
				defer close(finished)
				done <- lifecycle(context.Background(), func(p *parts) {
					started <- p
					p.start(p.caller, cfg, Clients{}, &store.Store{}, nil, nil)
				})
			}()
			t.Cleanup(func() {
				stderr.open()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-finished
			})
			p := <-started
			failed := func() error {
				p.mu.Lock()
				defer p.mu.Unlock()
				return p.err
			}

			time.Sleep(1200*time.Millisecond - 1)
			synctest.Wait()
			if err := failed(); err != nil {
				t.Fatalf("failed after %v, before its StartStall: %v", time.Since(began), err)
			}
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row before its start lines were written")
			}
			select {
			case <-p.armed:
				t.Fatal("start returned before its start lines were written or StartStall fired")
			default:
			}

			time.Sleep(1)
			synctest.Wait()
			if err := failed(); !errors.Is(err, ErrStartStalled) {
				t.Fatalf("after its StartStall, the process's failure is %v, want ErrStartStalled", err)
			}
			select {
			case <-p.armed:
			default:
				t.Fatal("start stayed blocked after StartStall ended the parts context")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after StartStall fired")
			}

			const exitAt = 1300*time.Millisecond + failStopLogWait
			time.Sleep(exitAt - time.Since(began) - 1)
			synctest.Wait()
			select {
			case code := <-exited:
				t.Fatalf("exited early with %d after %v, want %v", code, time.Since(began), exitAt)
			default:
			}
			time.Sleep(1)
			synctest.Wait()
			select {
			case code := <-exited:
				if code != 1 || time.Since(began) != exitAt {
					t.Fatalf("exited with %d after %v, want 1 after %v", code, time.Since(began), exitAt)
				}
			default:
				t.Fatal("the process did not exit while its standard error did not drain")
			}
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times before its start lines were written", n)
			}

			stderr.open()
			synctest.Wait()
			select {
			case err := <-done:
				if !errors.Is(err, ErrStartStalled) {
					t.Fatalf("a start line that never returned: %v, want ErrStartStalled", err)
				}
			default:
				t.Fatal("the process did not finish after its standard error drained")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after its standard error drained")
			}
		})
	})

	t.Run("ring_row_is_taken_only_after_the_start_lines_are_written", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19138)
			edgeLn := newServicePipeListener(19139)
			var (
				edgeStarted        <-chan struct{}
				joinedAfterStarted bool
				joinedAfterLines   int
			)
			ring := &recordingRing{
				joined: make(chan string, 1),
				onJoin: func(string) {
					joinedAfterLines = stderr.writtenCount()
					select {
					case <-edgeStarted:
						joinedAfterStarted = true
					default:
					}
				},
			}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			cfg.edgeMade = func(e *edge.Edge) { edgeStarted = e.PassTotalsStarted() }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			cfg.startStall = 1200 * time.Millisecond

			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			finished := make(chan struct{})
			started := make(chan *parts, 1)
			go func() {
				defer close(finished)
				done <- lifecycle(ctx, func(p *parts) {
					started <- p
					p.start(p.caller, cfg, Clients{}, &store.Store{}, nil, nil)
				})
			}()
			t.Cleanup(func() {
				stderr.open()
				cancel()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-finished
			})
			<-started

			synctest.Wait()
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row while the first start line was still held")
			}

			time.Sleep(100 * time.Millisecond)
			synctest.Wait()
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row before the first start line was released")
			}
			select {
			case addr := <-ring.joined:
				t.Fatalf("the node joined as %s while the first start line was held", addr)
			default:
			}

			releasedAt := time.Now()
			stderr.open()
			synctest.Wait()
			select {
			case addr := <-ring.joined:
				if addr != cfg.Address {
					t.Fatalf("joined as %q, want %q", addr, cfg.Address)
				}
			default:
				t.Fatal("the node did not take its ring row after the start lines were written")
			}
			if took := time.Since(releasedAt); took != 0 {
				t.Fatalf("joining waited %v after the start lines were released, want 0", took)
			}
			if !ring.hasRow(cfg.Address) {
				t.Fatal("the node's ring row is missing after joining")
			}
			if !joinedAfterStarted {
				t.Fatal("the node joined before PassTotalsStarted closed")
			}
			if joinedAfterLines != 3 {
				t.Fatalf("the node joined after %d start lines, want 3", joinedAfterLines)
			}

			cancel()
			synctest.Wait()
			select {
			case err := <-done:
				if err != nil {
					t.Fatalf("lifecycle = %v, want nil", err)
				}
			default:
				t.Fatal("the process did not stop after cancellation")
			}
		})
	})

	t.Run("systemd_stop_while_start_lines_are_held_fails_nothing_and_takes_no_ring_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19140)
			edgeLn := newServicePipeListener(19141)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			exited := make(chan int, 2)
			cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond,
				1200*time.Millisecond

			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			finished := make(chan struct{})
			started := make(chan *parts, 1)
			go func() {
				defer close(finished)
				done <- lifecycle(ctx, func(p *parts) {
					started <- p
					p.start(p.caller, cfg, Clients{}, &store.Store{}, nil, nil)
				})
			}()
			t.Cleanup(func() {
				stderr.open()
				cancel()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-finished
			})
			p := <-started

			synctest.Wait()
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row while the start lines were held")
			}

			time.Sleep(100 * time.Millisecond)
			cancel()
			synctest.Wait()
			if p.ctx.Err() == nil {
				t.Fatal("the parts context stayed live after systemd stopped the process")
			}
			select {
			case <-edgeLn.closed:
			default:
				t.Fatal("the edge kept waiting for its start lines after systemd stopped the process")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after systemd stopped the process")
			}

			// Past the lines' limit and the parts' StartStall.
			time.Sleep(2 * time.Second)
			synctest.Wait()
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("stopping while start lines were held failed the process: %v", err)
			}
			select {
			case code := <-exited:
				t.Fatalf("stopping while start lines were held exited with %d", code)
			default:
			}

			stderr.open()
			synctest.Wait()
			select {
			case err := <-done:
				if err != nil {
					t.Fatalf("lifecycle = %v, want nil", err)
				}
			default:
				t.Fatal("the process did not stop after its standard error drained")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after its standard error drained")
			}
			if n := edgeLn.accepts.Load(); n != 0 {
				t.Fatalf("edge listener accepted %d times while stopping", n)
			}
		})
	})

	t.Run("caller_stopped_with_live_parts_context_takes_no_ring_row_and_fails_nothing", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedAt := time.UnixMilli(1_788_307_140_000).UTC()
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19142)
			edgeLn := newServicePipeListener(19143)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return startedAt }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			cfg.failStop, cfg.startStall = 100*time.Millisecond, 1200*time.Millisecond

			callerCtx, cancelCaller := context.WithCancel(context.Background())
			p := &parts{caller: callerCtx, armed: make(chan struct{})}
			p.ctx, p.cancel = context.WithCancel(context.Background())
			waitOnce := sync.OnceFunc(p.wait)

			startDone := make(chan struct{})
			go func() {
				defer close(startDone)
				p.start(callerCtx, cfg, Clients{}, &store.Store{}, nil, nil)
			}()
			t.Cleanup(func() {
				cancelCaller()
				stderr.open()
				p.cancel()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-startDone
				waitOnce()
			})

			// The caller ends while a start-line write is held, the parts'
			// context still live.
			time.Sleep(100 * time.Millisecond)
			synctest.Wait()
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}
			select {
			case <-startDone:
				t.Fatal("start returned before its start lines were written or the caller ended")
			default:
			}
			stoppedAt := time.Now()
			cancelCaller()
			synctest.Wait()
			select {
			case <-startDone:
			default:
				t.Fatal("start kept waiting for its start lines after the caller ended")
			}
			if took := time.Since(stoppedAt); took != 0 {
				t.Fatalf("start returned %v after the caller ended, want 0", took)
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row though the caller had ended")
			}

			// Past the lines' limit and the parts' StartStall: the watchdog
			// was stopped as start returned, so it neither failed the process
			// nor ended its parts.
			time.Sleep(2 * time.Second)
			synctest.Wait()
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("start failed a process whose caller had ended: %v", err)
			}
			if p.ctx.Err() != nil {
				t.Fatal("the parts' StartStall ended the parts after start had returned")
			}

			stderr.open()
			p.cancel()
			waitOnce()
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after its standard error drained")
			}
		})
	})

	t.Run("lines_that_come_late_take_no_ring_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19148)
			edgeLn := newServicePipeListener(19149)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return time.UnixMilli(1_788_307_140_000).UTC() }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			// Lines that come at 301 ms, past a quarter of the parts'
			// StartStall, leave the node late for its ring join (the exact
			// quarter is the join subtests'); the parts' watchdog is not due
			// until 1200 ms, nor the edge's own wait until 1300 ms, so what
			// fails the process then is start.
			cfg.failStop, cfg.startStall = 100*time.Millisecond, 1200*time.Millisecond
			cfg.edgeMade = func(*edge.Edge) { time.Sleep(100 * time.Millisecond) }

			callerCtx, cancelCaller := context.WithCancel(context.Background())
			p := &parts{caller: callerCtx, armed: make(chan struct{})}
			p.ctx, p.cancel = context.WithCancel(context.Background())
			startDone := make(chan struct{})
			go func() {
				defer close(startDone)
				p.start(callerCtx, cfg, Clients{}, &store.Store{}, nil, nil)
			}()
			t.Cleanup(func() {
				cancelCaller()
				stderr.open()
				p.cancel()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-startDone
				p.wait()
			})

			time.Sleep(301 * time.Millisecond)
			stderr.open()
			synctest.Wait()
			select {
			case <-startDone:
			default:
				t.Fatal("start did not return once it was late for its ring join")
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row with lines that came late")
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if !errors.Is(err, ErrStartStalled) {
				t.Fatalf("start's failure is %v, want ErrStartStalled", err)
			}
		})
	})

	// startWithLinesWritten runs start with its start lines written at once,
	// waited run as start's wait for them ends (given the caller's cancel)
	// and listening, when set, in admission's listen, and returns the ring,
	// the parts, the config and start's end.
	startWithLinesWritten := func(t *testing.T, ids [2]int, waited func(cancel context.CancelFunc), listening func()) (*recordingRing, *parts, Config, <-chan struct{}) {
		saved := log.Writer()
		log.SetOutput(io.Discard)
		t.Cleanup(func() { log.SetOutput(saved) })
		admLn := newServicePipeListener(ids[0])
		edgeLn := newServicePipeListener(ids[1])
		ring := &recordingRing{}
		cfg := Defaults()
		cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
		cfg.Edge = EdgeConfig{
			Address:  edgeLn.Addr().String(),
			Listener: edgeLn,
			Upstream: "http://python.internal",
			Token:    "token-1",
		}
		cfg.edgeClock = func() time.Time { return time.UnixMilli(1_788_307_140_000).UTC() }
		cfg.warm = func() error { return nil }
		cfg.ringStore = ring
		cfg.failStop, cfg.startStall = 100*time.Millisecond, 1200*time.Millisecond
		callerCtx, cancelCaller := context.WithCancel(context.Background())
		cfg.edgeLinesWaited = func() { waited(cancelCaller) }
		if listening != nil {
			cfg.Listener = nil
			cfg.listen = func(string, string) (net.Listener, error) {
				listening()
				return admLn, nil
			}
		}
		p := &parts{caller: callerCtx, armed: make(chan struct{})}
		p.ctx, p.cancel = context.WithCancel(context.Background())
		startDone := make(chan struct{})
		go func() {
			defer close(startDone)
			p.start(callerCtx, cfg, Clients{}, &store.Store{}, nil, nil)
		}()
		t.Cleanup(func() {
			cancelCaller()
			p.cancel()
			_ = edgeLn.Close()
			_ = admLn.Close()
			<-startDone
			p.wait()
		})
		return ring, p, cfg, startDone
	}

	t.Run("a_stop_as_the_start_lines_are_written_takes_no_ring_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ring, p, cfg, done := startWithLinesWritten(t, [2]int{19144, 19145}, func(cancel context.CancelFunc) { cancel() }, nil)
			<-done
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row though the caller ended as its start lines were written")
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("a stop as the start lines were written failed the process: %v", err)
			}
		})
	})

	t.Run("a_node_late_for_its_ring_join_takes_no_ring_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			// Held in admission's listen, after its lines are written, past a
			// quarter of the parts' StartStall (300 ms of 1200 ms), the node
			// fails before its join rather than taking its row. Making the
			// edge takes a little fake time, so the hold is to an instant,
			// 300 ms after start began.
			began := time.Now()
			joinBy := began.Add(300 * time.Millisecond)
			ring, p, cfg, done := startWithLinesWritten(t, [2]int{19150, 19151}, func(context.CancelFunc) {}, func() {
				time.Sleep(time.Until(joinBy))
			})
			time.Sleep(time.Until(joinBy))
			synctest.Wait()
			select {
			case <-done:
			default:
				t.Fatal("start did not return once it was late for its ring join")
			}
			if took := time.Since(began); took != 300*time.Millisecond {
				t.Fatalf("start returned after %v, want 300ms", took)
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row though it was late for its join")
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if !errors.Is(err, ErrStartStalled) {
				t.Fatalf("start's failure is %v, want ErrStartStalled", err)
			}
		})
	})

	t.Run("a_node_in_time_for_its_ring_join_takes_its_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			justInTime := time.Now().Add(300*time.Millisecond - 1)
			ring, p, cfg, _ := startWithLinesWritten(t, [2]int{19152, 19153}, func(context.CancelFunc) {}, func() {
				time.Sleep(time.Until(justInTime))
			})
			// The test ring's read of the members waits for its context, so
			// the start goes no further; the join is what is looked at.
			time.Sleep(time.Until(justInTime))
			synctest.Wait()
			if !ring.hasRow(cfg.Address) {
				t.Fatal("the node took no ring row though it reached its join in time")
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("a node in time for its join failed: %v", err)
			}
		})
	})

	t.Run("an_admission_node_without_an_edge_has_no_join_limit", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			// A node with no edge waits for no lines, so a listen that takes
			// half its StartStall (600 ms of 1200 ms) leaves it time to join.
			saved := log.Writer()
			log.SetOutput(io.Discard)
			t.Cleanup(func() { log.SetOutput(saved) })
			admLn := newServicePipeListener(19156)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address = true, false, admLn.Addr().String()
			cfg.listen = func(string, string) (net.Listener, error) {
				time.Sleep(600 * time.Millisecond)
				return admLn, nil
			}
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			cfg.failStop, cfg.startStall = 100*time.Millisecond, 1200*time.Millisecond
			callerCtx, cancelCaller := context.WithCancel(context.Background())
			p := &parts{caller: callerCtx, armed: make(chan struct{})}
			p.ctx, p.cancel = context.WithCancel(context.Background())
			startDone := make(chan struct{})
			go func() {
				defer close(startDone)
				p.start(callerCtx, cfg, Clients{}, &store.Store{}, nil, nil)
			}()
			t.Cleanup(func() {
				cancelCaller()
				p.cancel()
				_ = admLn.Close()
				<-startDone
				p.wait()
			})
			// The test ring's read of the members waits for its context, so
			// the start goes no further; the join is what is looked at.
			time.Sleep(600 * time.Millisecond)
			synctest.Wait()
			if !ring.hasRow(cfg.Address) {
				t.Fatal("a node with no edge took no ring row after a slow listen")
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if err != nil {
				t.Fatalf("a node with no edge failed after a slow listen: %v", err)
			}
		})
	})

	t.Run("another_parts_failure_while_the_lines_are_held_ends_the_start", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			stderr := &stuckLog{release: make(chan struct{})}
			saved := log.Writer()
			log.SetOutput(stderr)
			t.Cleanup(func() { log.SetOutput(saved) })

			admLn := newServicePipeListener(19154)
			edgeLn := newServicePipeListener(19155)
			ring := &recordingRing{}
			cfg := Defaults()
			cfg.Admission, cfg.Auditor, cfg.Address, cfg.Listener = true, false, admLn.Addr().String(), admLn
			cfg.Edge = EdgeConfig{
				Address:  edgeLn.Addr().String(),
				Listener: edgeLn,
				Upstream: "http://python.internal",
				Token:    "token-1",
			}
			cfg.edgeClock = func() time.Time { return time.UnixMilli(1_788_307_140_000).UTC() }
			cfg.warm = func() error { return nil }
			cfg.ringStore = ring
			cfg.failStop, cfg.startStall = 100*time.Millisecond, 1200*time.Millisecond

			callerCtx, cancelCaller := context.WithCancel(context.Background())
			p := &parts{caller: callerCtx, armed: make(chan struct{})}
			p.ctx, p.cancel = context.WithCancel(context.Background())
			startDone := make(chan struct{})
			go func() {
				defer close(startDone)
				p.start(callerCtx, cfg, Clients{}, &store.Store{}, nil, nil)
			}()
			t.Cleanup(func() {
				cancelCaller()
				stderr.open()
				p.cancel()
				_ = edgeLn.Close()
				_ = admLn.Close()
				<-startDone
				p.wait()
			})

			time.Sleep(100 * time.Millisecond)
			synctest.Wait()
			if !stderr.isStuck() {
				t.Fatal("no start line reached the process's standard error")
			}
			errOther := errors.New("another part failed")
			failedAt := time.Now()
			p.fail(errOther)
			synctest.Wait()
			select {
			case <-startDone:
			default:
				t.Fatal("start kept waiting for its start lines after another part failed")
			}
			if took := time.Since(failedAt); took != 0 {
				t.Fatalf("start returned %v after another part failed, want 0", took)
			}
			p.mu.Lock()
			err := p.err
			p.mu.Unlock()
			if !errors.Is(err, errOther) {
				t.Fatalf("the process's failure is %v, want the other part's", err)
			}
			if ring.hasRow(cfg.Address) {
				t.Fatal("the node took its ring row after another part failed")
			}
		})
	})
}

// Lines written by the time the start lines' limit runs out count as
// written, whichever of the two the wait sees first: the limit is read where
// the wait is, so a process whose lines are written is never failed for
// them.
func TestStartLinesWrittenAsTheirLimitRunsOutCount(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		written := make(chan struct{})
		close(written)
		ctx, cancel := context.WithCancel(context.Background())
		err := lifecycle(ctx, func(p *parts) {
			defer cancel()
			for i := range 200 {
				if !p.startLinesWritten(p.ctx, written, 0) {
					t.Fatalf("lines written as their limit ran out did not count, try %d", i)
				}
			}
		})
		if err != nil {
			t.Fatalf("lines written as their limit ran out failed the process: %v", err)
		}
	})
}

// A process that systemd is stopping as the start lines' limit runs out is
// not failed for them, whichever of the two the wait sees first.
func TestStartLinesStoppedAsTheirLimitRunsOutFailNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		unwritten := make(chan struct{})
		ctx, cancel := context.WithCancel(context.Background())
		err := lifecycle(ctx, func(p *parts) {
			cancel()
			for i := range 200 {
				if p.startLinesWritten(context.Background(), unwritten, 0) {
					t.Fatalf("unwritten lines counted as written, try %d", i)
				}
			}
		})
		if err != nil {
			t.Fatalf("a process stopped as its start lines' limit ran out failed: %v", err)
		}
	})
}

type immediateWaiter struct{}

func (immediateWaiter) Wait(context.Context) (string, error) { return "msg-1", nil }

type recordingOwnerPublisher struct {
	mu      sync.Mutex
	records map[string][][]byte
}

func (p *recordingOwnerPublisher) Publish(lease string, data []byte) owner.Waiter {
	p.mu.Lock()
	if p.records == nil {
		p.records = map[string][][]byte{}
	}
	p.records[lease] = append(p.records[lease], slices.Clone(data))
	p.mu.Unlock()
	return immediateWaiter{}
}

func (*recordingOwnerPublisher) Resume(string) {}

type stagingRecordLog struct {
	s      *store.Store
	ref    store.LeaseRef
	mu     sync.Mutex
	staged map[string][]string
}

func (l *stagingRecordLog) Publish(authorization, kind, origin string, data []byte) frontdoor.Waiter {
	if kind == settlelog.FullRecord {
		sum := sha256.Sum256(data)
		errs, err := l.s.StageRecords(context.Background(), []store.StagedRecord{{
			Ref:             l.ref,
			AuthorizationID: authorization,
			Digest:          sum[:],
			Origin:          origin,
			Body:            slices.Clone(data),
			MessageID:       "msg-" + authorization + "-" + origin,
			PublishTime:     time.Now().UTC(),
		}})
		if err != nil || len(errs) != 1 || errs[0] != nil {
			panic(fmt.Sprintf("StageRecords failed: err=%v errs=%v", err, errs))
		}
		l.mu.Lock()
		if l.staged == nil {
			l.staged = map[string][]string{}
		}
		l.staged[authorization] = append(l.staged[authorization], origin)
		l.mu.Unlock()
	}
	return immediateWaiter{}
}

type noopAuditorRecordLog struct{}

func (noopAuditorRecordLog) Publish(string, string, []byte) auditor.Waiter { return immediateWaiter{} }

type staticMembers struct{ view ring.View }

func (m staticMembers) View() (ring.View, time.Time) { return m.view, time.Now().UTC() }

// TestEdgeAnsweredSettleOriginThroughOwnerPackAndAuditor verifies end to end on
// the Spanner emulator that a settle answered by the edge carries origin "edge"
// through the owner's settle-log record, the auditor's stored winner pack, and
// tr_gateway_authorization.settle_origins, while a settle the edge passes
// through (here via step 11's held-back hundredth) keeps Python's "async_v1".
func TestEdgeAnsweredSettleOriginThroughOwnerPackAndAuditor(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	endsWithinAMinute(t)
	ctx := context.Background()

	cfg := Defaults()
	cfg.Store.RequiredTier = 3
	cfg.Store.Window = 5 * time.Minute
	cfg.Key = key
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	s.SetInsertDeadline(10 * time.Minute)

	ws := workspace(t, 100_000)
	keyHash := storetest.UniqueID("kh-origin")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_key_limit", map[string]any{
			"key_hash": keyHash, "shard": int64(0), "usage": int64(0), "byok_usage": int64(0),
			"reserved": int64(0), "include_byok": true, "day_usage": int64(0),
			"week_usage": int64(0), "month_usage": int64(0),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	nodeAddr := storetest.UniqueID("node") + ":8080"
	epoch, _, err := s.Join(ctx, nodeAddr, []string{ring.OwnerRole, "frontdoor", "edge"})
	if err != nil {
		t.Fatal(err)
	}
	leaseID := store.NewLeaseID()
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	granted, err := s.Grant(ctx, store.GrantRequest{
		Workspace: ws, LeaseID: leaseID, Region: "us-central1",
		Owner: store.Owner{Node: nodeAddr, Epoch: epoch}, Amount: 10_000, KeyStatusVersion: 1,
	})
	if err != nil || granted.Refused != "" {
		t.Fatalf("Grant: %+v %v", granted, err)
	}

	pub := &recordingOwnerPublisher{}
	ownerCfg := cfg.agreed().Owner
	ownerCfg.Epoch = epoch
	ownerCfg.RecordOrigin = true
	ownerCfg.AnswerWait = 10 * time.Minute // a hang guard: the flusher ends the wait
	ownerCfg.NewAuthorization = func(lease string) (string, error) { return store.NewAuthorizationID(lease) }
	ownerCfg.Clock = func() time.Time { return time.Now().UTC() }
	ownerCfg.Enabled = func(string) bool { return true }
	ownerCfg.TopUps = owner.TopUps{}
	o, err := owner.New(ownerCfg, pub)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(o.Stop)
	lease, err := o.Take(leaseID, ws, 10_000, granted.Expiry)
	if err != nil {
		t.Fatal(err)
	}

	local, err := frontdoor.NewLocal(o, nodeAddr, "us-central1", key)
	if err != nil {
		t.Fatal(err)
	}
	recLog := &stagingRecordLog{s: s, ref: ref}
	fdCfg := cfg.agreed().FrontDoor
	fdCfg.Enabled = func(string) bool { return true }
	fdCfg.Owners = frontdoor.Direct{nodeAddr: local}
	fdCfg.Store = s
	fdCfg.Records = recLog
	fdCfg.Members = staticMembers{view: ring.View{Members: []store.Member{{Address: nodeAddr, State: store.Serving, Live: true, Roles: []string{ring.OwnerRole}}}}}
	fdCfg.Key = key
	fdCfg.Shards = func(string) int64 { return 1 }
	fdCfg.SendOrigin = true
	fdCfg.AnswerDigest = true
	// None of these is what this tests, so none ends before a slow emulator.
	fdCfg.OwnerWait = 10 * time.Minute
	fdCfg.PublishWait = 10 * time.Minute
	fdCfg.PublishMax = 10 * time.Minute
	fdCfg.AnswerWithin = time.Hour
	fdCfg.RevokeAfter = 0
	door, err := frontdoor.New(fdCfg)
	if err != nil {
		t.Fatal(err)
	}

	// Pick one normal authorization id (answered by the edge) and one held-back
	// authorization id (passed through to Python).
	prefix := storetest.UniqueID("gwa-orig")
	var edgeAuthID, passAuthID string
	for i := 0; edgeAuthID == "" || passAuthID == ""; i++ {
		cand := fmt.Sprintf("%s-%d", prefix, i)
		if marks.HeldBack(cand, marks.StepAnswers) {
			if passAuthID == "" {
				passAuthID = cand
			}
		} else if edgeAuthID == "" {
			edgeAuthID = cand
		}
	}

	// Mint Ed25519 keys for ticket verification and for edge policy / snapshot.
	ticketPub, ticketPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	polPub, polPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	b64url := base64.RawURLEncoding.EncodeToString
	const (
		ticketKid = "ticket-origin-k1"
		polKid    = "policy-origin-k1"
		endpoint  = "fixture-lab/model-v1@fixture-provider/prepaid"
		modelID   = "fixture-lab/model-v1"
		provider  = "fixture-provider"
		provName  = "Fixture Provider"
		fp        = "eaa930b9631b096516edf29b3777c02238dd0be8a718ec02241d00ee0c541353"
	)
	now := time.Now().UTC().Truncate(time.Second)
	nowUnix := now.Unix()
	const (
		rowPricing = `{"candidates":[{"endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid","price_history_version":1,"rates":{"cache_creation_micro_per_million":1250000,"cached_input_micro_per_million":1000000,"input_micro_per_million":1000000,"output_micro_per_million":2000000},"request_fee_micro":0,"rounding":"half_up_per_million","tiers":[]}],"kind":"endpoint","v":1}`
		snapJSON   = `{"candidates":[{"endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid","model_id":"fixture-lab/model-v1","output_convention":"includes_reasoning","price_history_version":1,"prompt_convention":"includes_cache","provider":"fixture-provider","rates":{"cache_creation_micro_per_million":1250000,"cached_input_micro_per_million":500000,"input_micro_per_million":1000000,"output_micro_per_million":2000000},"request_fee_micro":0,"rounding":"half_up_per_million","tiers":[],"usage_type":"Credits"}],"charge_cap":null,"kind":"credits_endpoint","minimum_charge":"one_micro_if_positive","tier_basis":"total_prompt","tier_boundary":"inclusive","tier_fallback":"last_tier","v":1}`
	)
	snapObj, err := billingv1.ParseSnapshot([]byte(snapJSON))
	if err != nil {
		t.Fatal(err)
	}
	snapHash, err := billingv1.CanonicalHash(snapObj)
	if err != nil {
		t.Fatal(err)
	}

	admitAndSeed := func(authID string) (leaseAuth string, body []byte) {
		t.Helper()
		resID := "res-" + authID
		nonce := "nonce-" + authID
		idemKey := "idem-" + authID
		scope := gwauth.ScopeOf(ws, keyHash, idemKey)
		admission := marks.Admission(authID, resID, scope, fp, 1000)
		adm, err := lease.Admit(owner.Admission{Estimate: 1000, Stream: true, Boot: []byte("boot-vec-1")})
		if err != nil {
			t.Fatal(err)
		}
		sealed, err := frontdoor.Seal(key, frontdoor.Envelope{
			Auth: adm.Auth, Workspace: ws, Lease: leaseID, Owner: nodeAddr,
			Estimate: 1000, Stream: true, EndOfLife: adm.EndOfLife, Admission: admission,
		})
		if err != nil {
			t.Fatal(err)
		}
		created := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
		payloadMap := map[string]any{
			"additional_cost_reservation_microdollars": 0,
			"app_id":                           "",
			"app_markup_basis_points":          0,
			"app_owner_user_id":                "",
			"candidate_endpoint_ids":           []string{endpoint},
			"candidate_model_ids":              []string{modelID},
			"created_at":                       "2026-10-14T12:00:00Z",
			"credit_reservation_id":            resID,
			"custom_model_markup_basis_points": 0,
			"custom_model_owner_user_id":       "",
			"endpoint_id":                      endpoint,
			"estimated_microdollars":           1000,
			"fastpath_end_of_life":             gwauth.EndOfLifeText(adm.EndOfLife),
			"fastpath_envelope":                sealed,
			"heartbeat_seq":                    0,
			"id":                               authID,
			"idempotency_fingerprint":          fp,
			"idempotency_key":                  idemKey,
			"invocation_nonce":                 nonce,
			"key_hash":                         keyHash,
			"lease_mark":                       marks.Settles,
			"model_id":                         modelID,
			"native_batch_eligible":            false,
			"pricing_snapshot":                 rowPricing,
			"provider":                         provider,
			"receipt_fee_basis_points":         0,
			"settled":                          false,
			"settlement":                       "local",
			"stage_d_boot_kid":                 "boot-vec-1",
			"stage_d_max_output_tokens":        30,
			"stage_d_prompt_tokens":            40,
			"stage_d_reason":                   gwauth.StageDOK,
			"usage_type":                       "Credits",
			"workspace_id":                     ws,
		}
		rawPayload, err := json.Marshal(payloadMap)
		if err != nil {
			t.Fatal(err)
		}
		tree, err := pyjson.Decode(rawPayload)
		if err != nil {
			t.Fatal(err)
		}
		canonPayload, err := pyjson.Canonical(tree)
		if err != nil {
			t.Fatal(err)
		}
		pricing := rowPricing
		zeroSeq := int64(0)
		authRow := gwauth.AuthorizationRow{
			AuthorizationID: authID, WorkspaceID: ws, KeyHash: keyHash, ReservationID: resID,
			ModelID: modelID, Provider: provider, UsageType: "Credits", EstimatedMicrodollars: 1000,
			CreatedAt: created, Payload: string(canonPayload), IdempotencyFingerprint: fp,
			StageDBootKid: "boot-vec-1", InvocationNonce: &nonce, PricingSnapshot: &pricing,
			HeartbeatSeq: &zeroSeq, LeaseID: leaseID, LeaseMark: marks.Settles,
		}
		resRow := gwauth.ReservationRow{
			ReservationID: resID, WorkspaceID: ws, KeyHash: keyHash, HoldUsageType: "Credits",
			AuthorizationID: authID, IdempotencyScope: scope, IdempotencyFingerprint: fp,
			ExpiresAt: now.Add(2 * time.Hour),
		}
		if out, code := s.InsertLeasedAuthorization(ctx, authRow, resRow); out != store.Inserted && out != store.Landed {
			t.Fatalf("InsertLeasedAuthorization(%s): outcome=%s code=%s", authID, out, code)
		}

		genID := gwauth.GenerationID(authID)
		claims := struct {
			AsyncEligible    bool   `json:"async_eligible"`
			Aud              string `json:"aud"`
			AuthorizationID  string `json:"authorization_id"`
			BillingAuthority string `json:"billing_authority"`
			Epoch            int64  `json:"epoch"`
			Exp              int64  `json:"exp"`
			GenerationID     string `json:"generation_id"`
			Iat              int64  `json:"iat"`
			InvocationNonce  string `json:"invocation_nonce"`
			Iss              string `json:"iss"`
			JournalRegion    string `json:"journal_region"`
			KeyID            string `json:"key_id"`
			ReservationID    string `json:"reservation_id"`
			RouteType        string `json:"route_type"`
			SettleOrigin     string `json:"settle_origin"`
			SnapshotHash     string `json:"snapshot_hash"`
			SnapshotVersion  int64  `json:"snapshot_version"`
			Streamed         bool   `json:"streamed"`
			WorkspaceID      string `json:"workspace_id"`
		}{
			AsyncEligible: true, Aud: "router-settlement", AuthorizationID: authID,
			BillingAuthority: "local", Epoch: 1, Exp: nowUnix + 240, GenerationID: genID,
			Iat: nowUnix - 60, InvocationNonce: nonce, Iss: "router-fixture",
			JournalRegion: "us-central1", KeyID: keyHash, ReservationID: resID,
			RouteType: "chat.completions", SettleOrigin: "typed", SnapshotHash: snapHash,
			SnapshotVersion: 1, Streamed: true, WorkspaceID: ws,
		}
		hdrB64 := b64url([]byte(`{"alg":"EdDSA","kid":"` + ticketKid + `","typ":"tr-async-settle-v1"}`))
		payB64 := b64url(routingsnapshot.CanonicalJSON(claims))
		sig := ed25519.Sign(ticketPriv, []byte(hdrB64+"."+payB64))
		ticket := hdrB64 + "." + payB64 + "." + b64url(sig)
		reqBody, err := json.Marshal(map[string]any{
			"billing_snapshot":  json.RawMessage(snapJSON),
			"settlement_ticket": ticket,
			"raw_usage": map[string]any{
				"cache_creation_tokens": 0, "cache_read_tokens": 0,
				"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 0,
			},
			"observed": map[string]any{
				"app_markup": 0, "authority": "local", "custom_markup": 0, "custom_model": false,
				"fusion": false, "image_cost": false, "liberty": false, "native_batch": false,
				"partner": false, "polyphemus": false, "private_tier_basis": false, "receipt_fee": 0,
				"request_fee": 0, "route_type": "chat.completions", "search_cost": false, "service_tier": nil,
				"streamed": true, "tool_cost": false, "typed": true, "usage_type": "Credits",
				"user_model": false, "video_cost": false,
			},
			"terminal": map[string]any{
				"authorization_id": authID, "billing_authority": "local", "charge_micro": 200, "epoch": 1,
				"generation_id": genID, "invocation_nonce": nonce, "journal_region": "us-central1",
				"key_id": keyHash, "route_type": "chat.completions", "selected_endpoint": endpoint,
				"snapshot_hash": snapHash, "snapshot_version": 1, "streamed": true, "terminal_kind": "settle",
				"usage": map[string]any{
					"cache_creation_tokens": 0, "cache_read_tokens": 0, "output_tokens": 50,
					"reasoning_tokens": 0, "total_prompt_tokens": 100, "uncached_input_tokens": 100,
				},
				"v": 1, "workspace_id": ws,
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		return adm.Auth, reqBody
	}

	edgeLeaseAuth, edgeBody := admitAndSeed(edgeAuthID)
	passLeaseAuth, passBody := admitAndSeed(passAuthID)

	// Sign the edge policy (answering ws) and routing snapshot, reusing
	// loadServiceSettleFixture's snapshot body so all v3 snapshot fields match.
	fx := loadServiceSettleFixture(t)
	answerWS := []string{ws}
	decideTrue := true
	pol := routingsnapshot.EdgePolicy{
		V: 1, Kind: routingsnapshot.PolicyKind, Plane: routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		IssuedAt: nowUnix - 5, RefreshAt: nowUnix - 5 + routingsnapshot.PolicyRefreshSeconds,
		NotAfter:             nowUnix - 5 + routingsnapshot.PolicyLifetimeSeconds,
		AcceptedImageDigests: []string{}, StageD: routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
		FastpathPilotWorkspaces: []string{}, FastpathPilotRegions: []string{"us-central1"},
		GatewayAuthorizeMaxInFlightPerKey: 10, AsyncSettleShadowWorkspaces: []string{},
		ConfiguredRegions: []string{"us-central1"}, PrimaryRegion: "us-central1", InternalModels: []string{},
		AsyncSettle: &routingsnapshot.AsyncSettle{AdmissionEnabled: true, TicketAuthority: true, TypedRecords: true},
		FastpathEdgeSettles: &routingsnapshot.EdgeSettles{
			DecideRoute: &decideTrue, Epoch: 1, JournalRegion: "us-central1",
			Keys: []routingsnapshot.EdgeSettleKey{{
				Aud: "router-settlement", Iss: "router-fixture", Kid: ticketKid,
				PublicKey: b64url(ticketPub),
			}},
			AnswerWorkspaces: &answerWS,
		},
	}
	polRaw, err := json.Marshal(pol)
	if err != nil {
		t.Fatal(err)
	}
	polTree, err := pyjson.Decode(polRaw)
	if err != nil {
		t.Fatal(err)
	}
	polBody, err := pyjson.Canonical(polTree)
	if err != nil {
		t.Fatal(err)
	}
	polSum := sha256.Sum256(polBody)
	polClaims, err := json.Marshal(routingsnapshot.PolicyClaims{
		Aud: edge.SnapshotAudience, Iss: edge.SnapshotIssuer, IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter,
		Plane: pol.Plane, SHA256: hex.EncodeToString(polSum[:]), Size: int64(len(polBody)), V: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	polSigning := b64url([]byte(fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, polKid, routingsnapshot.PolicyTyp))) +
		"." + b64url(polClaims)
	polManifest := polSigning + "." + b64url(ed25519.Sign(polPriv, []byte(polSigning)))
	polPubJSON := []byte(fmt.Sprintf(`{"body":%q,"kind":"tr-edge-policy-publication","manifest":%q,"v":1}`,
		base64.StdEncoding.EncodeToString(polBody), polManifest))

	var fxSnapPub struct {
		Body string `json:"body"`
	}
	if err := json.Unmarshal(fx.snapshotPub, &fxSnapPub); err != nil {
		t.Fatal(err)
	}
	fxSnapBytes, err := base64.StdEncoding.DecodeString(fxSnapPub.Body)
	if err != nil {
		t.Fatal(err)
	}
	var snapObjV3 routingsnapshot.Snapshot
	if err := json.Unmarshal(fxSnapBytes, &snapObjV3); err != nil {
		t.Fatal(err)
	}
	snapObjV3.CompiledAt = nowUnix - 60
	snapObjV3.NotAfter = nowUnix - 60 + 3600
	snapObjV3.Endpoints[0].Epochs[0].StartsAt = snapObjV3.CompiledAt
	snapRaw, err := json.Marshal(snapObjV3)
	if err != nil {
		t.Fatal(err)
	}
	snapTree, err := pyjson.Decode(snapRaw)
	if err != nil {
		t.Fatal(err)
	}
	snapBody, err := pyjson.Dumps(snapTree, pyjson.Options{SortKeys: false, EnsureASCII: true})
	if err != nil {
		t.Fatal(err)
	}
	snapSum := sha256.Sum256(snapBody)
	snapClaims, err := json.Marshal(routingsnapshot.Claims{
		Aud: edge.SnapshotAudience, CompiledAt: snapObjV3.CompiledAt, Iss: edge.SnapshotIssuer,
		NotAfter: snapObjV3.NotAfter, Plane: snapObjV3.Plane, SHA256: hex.EncodeToString(snapSum[:]),
		Size: int64(len(snapBody)), SourceRevision: "test-rev", V: 3,
	})
	if err != nil {
		t.Fatal(err)
	}
	snapSigning := b64url([]byte(fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, polKid, routingsnapshot.Typ))) +
		"." + b64url(snapClaims)
	snapManifest := snapSigning + "." + b64url(ed25519.Sign(polPriv, []byte(snapSigning)))
	snapPubJSON, err := json.Marshal(map[string]any{
		"v": 1, "kind": "tr-routing-snapshot-publication", "manifest": snapManifest,
		"body": base64.StdEncoding.EncodeToString(snapBody), "refresh_at": snapObjV3.CompiledAt + 3600,
	})
	if err != nil {
		t.Fatal(err)
	}

	rules := asyncsettle.Rules{
		Keys: []asyncsettle.Key{{
			Kid: ticketKid, PublicKey: b64url(ticketPub),
			Issuer: "router-fixture", Audience: "router-settlement",
		}},
		JournalRegion: "us-central1", Epoch: 1, Decide: true,
	}
	var pyHits atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/internal/fastpath/edge-policy":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(polPubJSON)
		case "/internal/fastpath/routing-snapshot":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(snapPubJSON)
		case "/internal/gateway/settle":
			pyHits.Add(1)
			raw, err := io.ReadAll(r.Body)
			if err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			parsed, why := asyncsettle.Read(raw, rules, nowUnix)
			if why != asyncsettle.ReasonNone || parsed == nil {
				http.Error(w, string(why), http.StatusBadRequest)
				return
			}
			if parsed.AuthorizationID != passAuthID {
				t.Errorf("upstream Python received %s, expected only held-back %s", parsed.AuthorizationID, passAuthID)
			}
			row, found, err := s.ReadSettleRow(r.Context(), parsed.AuthorizationID)
			if err != nil || !found {
				http.Error(w, "row not found", http.StatusInternalServerError)
				return
			}
			ask, why := asyncsettle.Compose(parsed, row, provName)
			if why != asyncsettle.ReasonNone || ask == nil {
				http.Error(w, string(why), http.StatusInternalServerError)
				return
			}
			// Python's async-v1 handler settles with Origin "async_v1" (Compose's origin).
			ans := door.Settle(r.Context(), ask.Settle)
			if ans.Status != frontdoor.Won {
				http.Error(w, string(ans.Status), http.StatusServiceUnavailable)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(ask.Won)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(upstream.Close)

	upURL, _ := url.Parse(upstream.URL)
	polURL, _ := url.Parse(upstream.URL + "/internal/fastpath/edge-policy")
	snapURL, _ := url.Parse(upstream.URL + "/internal/fastpath/routing-snapshot")

	var polOnce, snapOnce sync.Once
	polReady := make(chan struct{})
	snapReady := make(chan struct{})
	// Each loop is held where it says that it installed, until both have and
	// are told to end: neither asks again, so none is cut short as it reads.
	ended := make(chan struct{})
	holder := &edge.LateAdmitter{}
	holder.Bind(door)
	e, err := edge.New(edge.Config{
		Token: "token-1", Upstream: upURL, Boots: storeBoots{s},
		Clock:    func() time.Time { return now },
		Admitter: holder,
		Snapshot: edge.SnapshotConfig{URL: snapURL, Keys: []edge.SnapshotKey{{Kid: polKid, PublicKey: polPub}}, Plane: "gcp/us-central1", Timeout: 10 * time.Minute},
		Policy:   edge.PolicyConfig{URL: polURL, Keys: []edge.SnapshotKey{{Kid: polKid, PublicKey: polPub}}, Plane: "gcp/us-central1", Timeout: 10 * time.Minute},
		// An hour: how long the emulator takes to read a row is not what this tests.
		Settles: &edge.SettleConfig{Rows: s, Records: s, ReadWithin: time.Hour},
		// A dial with no time of its own: the test's guard ends one that hangs.
		Transport: edge.NewTransport((&net.Dialer{}).DialContext),
		Logf: func(format string, args ...any) {
			line := fmt.Sprintf(format, args...)
			if strings.Contains(line, "outcome=refused") || strings.Contains(line, "outcome=failed") {
				t.Errorf("unexpected edge poll error: %s", line)
				polOnce.Do(func() { close(polReady) })
				snapOnce.Do(func() { close(snapReady) })
			}
			if strings.Contains(line, "fastpath edge policy: poll status=200 outcome=installed") {
				polOnce.Do(func() { close(polReady) })
				<-ended
			}
			if strings.Contains(line, "fastpath edge snapshot: poll status=200 outcome=installed") {
				snapOnce.Do(func() { close(snapReady) })
				<-ended
			}
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	runCtx, cancelRun := context.WithCancel(ctx)
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		e.Run(runCtx)
	}()
	edgeSrv := httptest.NewServer(e)
	t.Cleanup(func() {
		edgeSrv.Close()
		cancelRun()
		<-runDone
		e.WaitSettles(context.Background())
	})
	<-polReady
	<-snapReady
	cancelRun()
	close(ended)
	<-runDone

	postSettle := func(body []byte) {
		t.Helper()
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, edgeSrv.URL+"/internal/gateway/settle", bytes.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(edge.TokenHeader, "token-1")
		req.Header.Set("X-TR-Settlement-Mode", "async-v1")
		resp, err := edgeSrv.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			raw, _ := io.ReadAll(resp.Body)
			t.Fatalf("edge settle status=%d body=%s", resp.StatusCode, raw)
		}
	}
	postSettle(edgeBody)
	postSettle(passBody)
	e.WaitSettles(ctx)
	if pyHits.Load() != 1 {
		t.Fatalf("upstream python hits = %d, want 1 (held-back settle only)", pyHits.Load())
	}

	// The full record's own message has the origin too.
	recLog.mu.Lock()
	staged := maps.Clone(recLog.staged)
	recLog.mu.Unlock()
	if want := map[string][]string{edgeLeaseAuth: {"edge"}, passLeaseAuth: {"async_v1"}}; !maps.EqualFunc(staged, want, slices.Equal) {
		t.Fatalf("full records published with origins %v, want %v", staged, want)
	}

	// 1. Check the owner's settle-log records as owner/origin_test.go reads them.
	pub.mu.Lock()
	rawRecords := slices.Clone(pub.records[leaseID])
	pub.mu.Unlock()
	loaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	al, err := auditor.Load(ref, loaded, cfg.Store.Skew)
	if err != nil {
		t.Fatal(err)
	}
	gotOwnerOrigins := map[string]string{}
	for _, raw := range rawRecords {
		r, err := record.Decode(raw)
		if err != nil {
			t.Fatalf("record.Decode(%s): %v", raw, err)
		}
		if r.Kind == record.Settle {
			gotOwnerOrigins[r.Auth] = r.Origin
			if !strings.Contains(string(raw), `"origin":"`+r.Origin+`"`) {
				t.Fatalf("owner record JSON missing origin %q: %s", r.Origin, raw)
			}
		}
		if out, err := al.Apply(r, now); err != nil || out != auditor.Applied {
			t.Fatalf("auditor Apply(%s): out=%v err=%v", r.Kind, out, err)
		}
	}
	wantOwnerOrigins := map[string]string{edgeLeaseAuth: "edge", passLeaseAuth: "async_v1"}
	if len(gotOwnerOrigins) != len(wantOwnerOrigins) ||
		gotOwnerOrigins[edgeLeaseAuth] != "edge" || gotOwnerOrigins[passLeaseAuth] != "async_v1" {
		t.Fatalf("owner record origins = %v, want %v", gotOwnerOrigins, wantOwnerOrigins)
	}

	// Commit the auditor's pack to Spanner and run pending settle writes.
	results, _, err := s.Commit(ctx, []store.CommitRequest{al.Request()})
	if err != nil || len(results) != 1 || results[0].Refused != "" {
		t.Fatalf("auditor Commit: results=%+v err=%v", results, err)
	}

	// 2. Check the stored winner pack as auditor/origin_test.go and faults_test.go read it.
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	gotPackOrigins := map[string]string{}
	for _, p := range packs {
		for _, w := range p.Winners {
			_, _, origin, err := store.SettleWork(w.Work)
			if err != nil {
				t.Fatalf("SettleWork(%s): %v", w.AuthorizationID, err)
			}
			gotPackOrigins[w.AuthorizationID] = origin.Origin
		}
	}
	if len(gotPackOrigins) != 2 || gotPackOrigins[edgeLeaseAuth] != "edge" || gotPackOrigins[passLeaseAuth] != "async_v1" {
		t.Fatalf("pack origins = %v, want %v", gotPackOrigins, wantOwnerOrigins)
	}

	// 3. Do the pack's pending work and check tr_gateway_authorization.settle_origins.
	pending, err := auditor.NewPending(auditor.PendingConfig{
		Store: s, Records: noopAuditorRecordLog{}, Every: time.Hour, Limit: 100, Wait: 10 * time.Minute,
		Alert: func(subject, what string) { t.Errorf("unexpected pending alert: %s %s", subject, what) },
		Settles: &auditor.SettleRowsConfig{
			Store: s,
			Open:  cfg.openHold,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range packs {
		// As the sweep does, ask again after a store call that ran out of its time.
		done, err := pending.Do(ctx, ref, p)
		for errors.Is(err, context.DeadlineExceeded) || spanner.ErrCode(err) == codes.DeadlineExceeded {
			done, err = pending.Do(ctx, ref, p)
		}
		if err != nil || !done {
			t.Fatalf("Do: done=%v err=%v", done, err)
		}
	}

	readOrigins := func(authID string) []string {
		t.Helper()
		row, err := shared.Single().ReadRow(ctx, "tr_gateway_authorization", spanner.Key{authID},
			[]string{"settled", "finalization_outcome", "settle_origins"})
		if err != nil {
			t.Fatalf("ReadRow(%s): %v", authID, err)
		}
		var settled bool
		var outcome string
		var origins []spanner.NullString
		if err := row.Columns(&settled, &outcome, &origins); err != nil {
			t.Fatalf("Columns(%s): %v", authID, err)
		}
		if !settled || outcome != "settled" {
			t.Fatalf("%s not settled: settled=%v outcome=%q", authID, settled, outcome)
		}
		var out []string
		for _, o := range origins {
			if o.Valid {
				out = append(out, o.StringVal)
			}
		}
		return out
	}
	if got := readOrigins(edgeAuthID); !slices.Equal(got, []string{"edge"}) {
		t.Fatalf("edge-answered settle_origins = %v, want [edge]", got)
	}
	if got := readOrigins(passAuthID); !slices.Equal(got, []string{"async_v1"}) {
		t.Fatalf("passed-through settle_origins = %v, want [async_v1]", got)
	}
}

func TestStoreBootsCopiesDeclaresMessagesHeartbeat(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	public, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	x := base64.RawURLEncoding.EncodeToString(public)
	s, err := store.New(shared, Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	boots := storeBoots{s}

	cases := []struct {
		name   string
		suffix string
		want   bool
	}{
		{"true", `,"declares_messages_heartbeat":true}`, true},
		{"false", `,"declares_messages_heartbeat":false}`, false},
		{"absent", `}`, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			kid := storetest.UniqueID("boot-msg-" + tc.name)
			body := `{"kid":"` + kid + `","jwk":{"kty":"OKP","crv":"Ed25519","x":"` + x + `"},"approved":true,"verified":true,` +
				`"image_digest":"sha256:abc","attestation_kind":"gcp-cs-jwt","registered_at":"2026-10-19T00:00:00Z",` +
				`"declares_usage_heartbeat":true,"declares_stream_open_heartbeat":false,` +
				`"declares_idempotency_key_source":false,"declares_settle_outbox":false` + tc.suffix
			if _, err := shared.Apply(ctx, []*spanner.Mutation{
				spanner.Insert("tr_entities", []string{"kind", "id", "body", "updated_at"},
					[]any{"spend_lease_boot", kid, body, spanner.CommitTimestamp}),
			}); err != nil {
				t.Fatal(err)
			}
			got, found, err := boots.Boot(ctx, kid)
			if err != nil || !found {
				t.Fatalf("Boot(%s): found=%v err=%v", kid, found, err)
			}
			if got.Kid != kid || !got.PublicKey.Equal(public) || !got.Verified || got.ImageDigest != "sha256:abc" ||
				!got.DeclaresUsageHeartbeat || got.DeclaresMessagesHeartbeat != tc.want {
				t.Fatalf("Boot(%s) = %+v, want DeclaresMessagesHeartbeat=%v", kid, got, tc.want)
			}
		})
	}
}
