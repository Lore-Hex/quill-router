package service

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edge"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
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
	case <-time.After(20 * time.Second):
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
// none, both silently, so the wiring is held here. It needs no Spanner: the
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
