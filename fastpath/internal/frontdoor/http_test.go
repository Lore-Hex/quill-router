package frontdoor

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// node is a node on the network: an httptest server at its address, with
// the owner's part if it has an owner and a front door.
type node struct {
	srv    *httptest.Server
	addr   string
	url    string
	local  *Local
	owner  *owner.Owner
	grants *fakeGrants
	door   *FrontDoor
	store  *fakeStore
}

func initNode(t *testing.T, addr, url string, withOwner bool, client *http.Client, peers Peers, answerWait time.Duration) *node {
	t.Helper()
	n := &node{addr: addr, url: url}
	if withOwner {
		c := &clock{now: start}
		n.grants = &fakeGrants{expiry: start.Add(time.Minute)}
		cfg := ownerConfig(c, n.grants)
		if answerWait > 0 {
			cfg.AnswerWait = answerWait
		}
		o, err := owner.New(cfg, &fakeLog{records: map[string][][]byte{}})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(o.Stop)
		n.owner = o
		if n.local, err = NewLocal(o, n.addr, "us-central1", key); err != nil {
			t.Fatal(err)
		}
	}
	if client == nil {
		client = &http.Client{Timeout: time.Minute}
	}
	ev := &events{}
	n.store = &fakeStore{ev: ev}
	door, err := New(Config{Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"}, Store: n.store,
		Records: &fakeRecords{ev: ev}, Members: fakeMembers{owners(n.addr)}, Key: key,
		Shards: func(string) int64 { return 1 }, OwnerWait: 2 * time.Second, PublishWait: time.Second, Self: n.addr,
		Peers: peers, PeerWait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	n.door = door
	return n
}

// newNode starts a node. With an owner, its owner admits under leases its
// shards' top-ups are granted; its front door reaches owners through
// client, the node itself its one member, and peers through peers.
func newNode(t *testing.T, withOwner bool, client *http.Client, peers Peers) *node {
	t.Helper()
	srv := httptest.NewUnstartedServer(nil)
	addr := srv.Listener.Addr().String()
	// Real time passes on a socket: no wait of the node's ends before the test does.
	n := initNode(t, addr, "http://"+addr, withOwner, client, peers, time.Hour)
	n.door.cfg.OwnerWait, n.door.cfg.PeerWait, n.door.cfg.PublishWait = time.Hour, time.Hour, time.Hour
	n.srv = srv
	srv.Config.Handler = Handler(n.door, n.local)
	srv.Start()
	t.Cleanup(srv.Close)
	return n
}

// newMeshNode registers a node on mesh, with no listening socket, for tests
// running inside a synctest bubble.
func newMeshNode(t *testing.T, mesh *meshTransport, addr string, withOwner bool, client *http.Client, peers Peers) *node {
	t.Helper()
	if client == nil {
		client = &http.Client{Transport: mesh}
	}
	n := initNode(t, addr, "http://"+addr, withOwner, client, peers, 0)
	mesh.handlers[addr] = Handler(n.door, n.local)
	return n
}

// TestANodeServesItsGatewaysOverTheNetwork: a gateway's authorize,
// heartbeat, settle and refund, through the node's front door to its owner,
// each over the network.
func TestANodeServesItsGatewaysOverTheNetwork(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		mesh := &meshTransport{handlers: map[string]http.Handler{}}
		client := &http.Client{Transport: mesh}
		n := newMeshNode(t, mesh, "node-a:8080", true, client, nil)
		gw := Gateway{Client: client, Base: n.url}
		admit := func(stream bool) Authorized {
			t.Helper()
			req := AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: stream, Boot: []byte("boot")}
			got, err := gw.Authorize(ctx, req)
			if err != nil {
				t.Fatal(err)
			}
			if got.Status == Busy {
				synctest.Wait()
				if got, err = gw.Authorize(ctx, req); err != nil {
					t.Fatal(err)
				}
			}
			return got
		}
		got := admit(true)
		if got.Status != Admitted || !got.EndOfLife.Equal(start.Add(time.Hour)) {
			t.Fatalf("the authorize: %+v", got)
		}
		e, err := Open(key, got.Envelope)
		if err != nil || e.Owner != n.addr {
			t.Fatalf("the envelope %+v %v, the node at %s", e, err, n.addr)
		}
		hb, err := gw.Heartbeat(ctx, HeartbeatOf{Envelope: got.Envelope, GatewaySeq: 1, Hash: hash("h1"), Usage: 2,
			Running: 3, Basis: []byte("terms")})
		if err != nil || hb.Status != Accepted {
			t.Fatalf("the heartbeat: %+v %v", hb, err)
		}
		won, err := gw.Settle(ctx, settle(got.Envelope))
		if err != nil || !reflect.DeepEqual(won, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("the settle: %+v %v", won, err)
		}
		other := admit(false)
		refunded, err := gw.Refund(ctx, RefundOf{Envelope: other.Envelope, Money: []byte("{}")})
		if err != nil || !reflect.DeepEqual(refunded, TerminalAnswer{Status: Won, Kind: record.Refund}) {
			t.Fatalf("the refund: %+v %v", refunded, err)
		}
		if err := (HTTPOwners{Client: client, Scheme: "http"}).Ping(ctx, n.addr); err != nil {
			t.Fatalf("a ping: %v", err)
		}
	})
}

// TestAGatewaysAuthorizeCrossesTheNetworkWhole: a gateway's authorize over
// the network reaches its shard's owner with all it says, the boot's
// declaration of the heartbeat at stream open and a stream's ceiling too.
func TestAGatewaysAuthorizeCrossesTheNetworkWhole(t *testing.T) {
	f := newDoor(t, 1)
	f.door.cfg.OwnerWait = time.Minute
	e, _ := envelope(t)
	srv := httptest.NewServer(Handler(f.door, nil))
	t.Cleanup(srv.Close)
	gw := Gateway{Client: &http.Client{Timeout: time.Minute}, Base: srv.URL}
	for _, a := range []AuthorizeOf{
		{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: true},
		{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true, Boot: []byte("boot")},
		{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true, Boot: []byte("boot"), Ceiling: 90},
		{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true, Boot: []byte("boot"), Admission: strings.Repeat("a1", 32)},
	} {
		e.Admission = a.Admission
		sealed, err := Seal(key, e)
		if err != nil {
			t.Fatal(err)
		}
		f.owners.admitted[0] = OwnerAdmitted{Status: Admitted, Envelope: sealed, EndOfLife: start.Add(time.Hour)}
		got, err := gw.Authorize(context.Background(), a)
		if err != nil || got.Status != Admitted {
			t.Fatalf("the authorize: %+v %v", got, err)
		}
	}
	if got, err := gw.Authorize(context.Background(), AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40,
		Stream: true, Boot: []byte("boot"), Ceiling: -1}); err != nil || got.Status != Invalid {
		t.Fatalf("a negative ceiling: %+v %v", got, err)
	}
	for _, bad := range []string{"a1", strings.Repeat("A1", 32), strings.Repeat("g", 64), strings.Repeat("a1", 33)} {
		if got, err := gw.Authorize(context.Background(), AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40,
			Stream: true, Boot: []byte("boot"), Admission: bad}); err != nil || got.Status != Invalid {
			t.Fatalf("an admission of %s: %+v %v", bad, got, err)
		}
	}
	want := []OwnerAuthorize{
		{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: true},
		{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot")},
		{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), Ceiling: 90},
		{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), Admission: strings.Repeat("a1", 32)},
	}
	if !reflect.DeepEqual(f.owners.authorizes, want) {
		t.Fatalf("the owner was sent %+v, want %+v", f.owners.authorizes, want)
	}
}

// TestADeclaredStreamWithNoHeartbeatIsReleased: an authorize sent to an
// owner, over the network or in the process, says whether its boot declares
// the heartbeat at stream open, and the owner keeps it: once the
// first-heartbeat allowance and the grace pass, a declared stream's hold
// with no heartbeat issued is released, and neither an undeclared stream's
// nor a declared stream's that heartbeated is.
func TestADeclaredStreamWithNoHeartbeatIsReleased(t *testing.T) {
	for _, network := range []bool{true, false} {
		t.Run(fmt.Sprint("network=", network), func(t *testing.T) { declaredStreamReleased(t, network) })
	}
}

func declaredStreamReleased(t *testing.T, network bool) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newLocalWith(t, func(c *owner.Config) {
			c.Grace, c.FirstHeartbeat, c.Records = 10*time.Second, 5*time.Second, fakeRecordTopic{}
		})
		var owners Owners = Direct{"node-a": f.local}
		address := "node-a"
		if network {
			mesh := &meshTransport{handlers: map[string]http.Handler{address: Handler(nil, f.local)}}
			owners = HTTPOwners{Client: &http.Client{Transport: mesh}, Scheme: "http"}
		}
		admit := func(open bool) Envelope {
			t.Helper()
			req := OwnerAuthorize{Workspace: "ws-1", Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: open}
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
			e, err := Open(key, got.Envelope)
			if got.Status != Admitted || err != nil {
				t.Fatalf("an authorize: %+v %v", got, err)
			}
			return e
		}
		declared, undeclared, beating := admit(true), admit(false), admit(true)
		if got := f.local.Heartbeat(ctx, OwnerHeartbeat{Lease: beating.Lease, Auth: beating.Auth, GatewaySeq: 1,
			Hash: hash("b1"), Basis: []byte("terms")}); got.Status != Accepted {
			t.Fatalf("the heartbeat: %+v", got)
		}
		f.clock.advance(14 * time.Second)
		if err := f.owner.Reap(ctx); err != nil {
			t.Fatal(err)
		}
		if got := f.log.kinds(t, declared.Lease)[declared.Auth]; len(got) != 0 {
			t.Fatalf("released before its allowance and grace passed: %v", got)
		}
		f.clock.advance(2 * time.Second)
		if err := f.owner.Reap(ctx); err != nil {
			t.Fatal(err)
		}
		kinds := f.log.kinds(t, declared.Lease)
		if declared.Lease != undeclared.Lease || declared.Lease != beating.Lease ||
			!slices.Equal(kinds[declared.Auth], []record.Kind{record.Release}) || len(kinds[undeclared.Auth]) != 0 ||
			!slices.Equal(kinds[beating.Auth], []record.Kind{record.Heartbeat}) {
			t.Fatalf("the records of %s, %s and %s: %v", declared.Auth, undeclared.Auth, beating.Auth, kinds)
		}
	})
}

// TestAnUndeclaredAuthorizeReadsAsBefore: an authorize that declares no
// heartbeat at stream open is sent as authorizes were before the
// declaration, so a node from before it, which refuses a field it does not
// know, takes it, the gateway's and the front door's both; a declared one it
// refuses.
func TestAnUndeclaredAuthorizeReadsAsBefore(t *testing.T) {
	ctx := context.Background()
	// before is a node from before the declaration, which reads the
	// authorize into into, refusing a field it does not know, and answers
	// answer.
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
	var gatewaysAuthorize struct {
		Workspace, Request string
		Estimate           int64
		Stream             bool
		Boot               []byte
	}
	door := before(&gatewaysAuthorize, Authorized{Status: Admitted, Envelope: "sealed"})
	gw := Gateway{Client: &http.Client{Timeout: time.Minute}, Base: door.URL}
	var ownersAuthorize struct {
		Workspace string
		Shard     int64
		Estimate  int64
		Stream    bool
		Boot      []byte
	}
	owner := before(&ownersAuthorize, OwnerAdmitted{Status: Admitted, Envelope: "sealed"})
	owners := HTTPOwners{Client: &http.Client{Timeout: time.Minute}, Scheme: "http"}
	for _, open := range []bool{false, true} {
		got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true,
			Boot: []byte("boot"), OpenHeartbeat: open})
		if taken := err == nil && got.Status == Admitted; taken == open {
			t.Fatalf("declared %v, the gateway's authorize to a front door from before: %+v %v", open, got, err)
		}
		admitted, err := owners.Authorize(ctx, owner.Listener.Addr().String(), OwnerAuthorize{Workspace: "ws-1",
			Estimate: 40, Stream: true, Boot: []byte("boot"), OpenHeartbeat: open})
		if taken := err == nil && admitted.Status == Admitted; taken == open {
			t.Fatalf("declared %v, the authorize to an owner from before: %+v %v", open, admitted, err)
		}
	}
	if gatewaysAuthorize.Workspace != "ws-1" || ownersAuthorize.Workspace != "ws-1" || !ownersAuthorize.Stream {
		t.Fatalf("what the nodes from before read: %+v, %+v", gatewaysAuthorize, ownersAuthorize)
	}
	// A stream's ceiling (docs/design/fast-admission-streams.md section 12)
	// is sent the same way: only when set, so a node from before it refuses
	// only an authorize that carries one.
	got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40, Stream: true,
		Boot: []byte("boot"), Ceiling: 90})
	if err == nil && got.Status == Admitted {
		t.Fatalf("a ceiling, the gateway's authorize to a front door from before: %+v", got)
	}
	admitted, err := owners.Authorize(ctx, owner.Listener.Addr().String(), OwnerAuthorize{Workspace: "ws-1",
		Estimate: 40, Stream: true, Boot: []byte("boot"), Ceiling: 90})
	if err == nil && admitted.Status == Admitted {
		t.Fatalf("a ceiling, the authorize to an owner from before: %+v", admitted)
	}
}

// answering is a server that answers each request with status and body.
func answering(t *testing.T, status int, body string) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(srv.Close)
	return srv.Listener.Addr().String()
}

// TestAnOwnerNotReachedOverTheNetwork: no answer, an answer other than a
// 200 though its body reads, a 200 whose body is not one JSON value of the
// answer's kind, one cut short, or an answer from a node the one addressed
// redirects to, is an owner not reached.
func TestAnOwnerNotReachedOverTheNetwork(t *testing.T) {
	endsWithinAMinute(t)
	ctx := context.Background()
	h := HTTPOwners{Client: &http.Client{Timeout: time.Minute}, Scheme: "http"}
	good := answering(t, http.StatusOK, `{"Status":"won","Charge":0}`)
	// A connected socket owns its local port but does not listen on it.
	// Closing a test listener instead lets a later server reuse its port.
	held, err := net.DialTimeout("tcp", good, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	defer held.Close()
	gone := held.LocalAddr().String()
	redirecting := func(to string) string {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, "http://"+to+r.URL.Path, http.StatusTemporaryRedirect)
		}))
		t.Cleanup(srv.Close)
		return srv.Listener.Addr().String()
	}
	pinged := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	defer pinged.Close()
	cut := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", "100")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"Status":"won","Charge":0}`))
		w.(http.Flusher).Flush() // the client reads the value before the cut
		panic(http.ErrAbortHandler)
	}))
	defer cut.Close()
	for name, addr := range map[string]string{
		"no answer":                gone,
		"a 500 that reads":         answering(t, http.StatusInternalServerError, `{}`),
		"not JSON":                 answering(t, http.StatusOK, "not json"),
		"a field the answer lacks": answering(t, http.StatusOK, `{"Error":"owner not reached"}`),
		"two values":               answering(t, http.StatusOK, `{} {}`),
		"null":                     answering(t, http.StatusOK, `null`),
		"past its bound":           answering(t, http.StatusOK, `{}`+strings.Repeat(" ", maxBody)),
		"cut short":                cut.Listener.Addr().String(),
		"a redirect":               redirecting(good),
	} {
		if _, err := h.Authorize(ctx, addr, OwnerAuthorize{}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("%s: an authorize: %v", name, err)
		}
		if _, err := h.Heartbeat(ctx, addr, OwnerHeartbeat{}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("%s: a heartbeat: %v", name, err)
		}
		if _, err := h.Terminal(ctx, addr, OwnerTerminal{}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("%s: a terminal: %v", name, err)
		}
	}
	noCharge := answering(t, http.StatusOK, `{"Status":"won","Kind":"settle"}`)
	if _, err := h.Terminal(ctx, noCharge, OwnerTerminal{}); !errors.Is(err, ErrUnreachable) {
		t.Fatalf("a settle won with no charge: %v", err)
	}
	if got, err := h.Terminal(ctx, good, OwnerTerminal{}); err != nil || got.Status != Won {
		t.Fatalf("an owner that answers: %+v %v", got, err)
	}
	for name, addr := range map[string]string{"no answer": gone, "a 500": answering(t, http.StatusInternalServerError, `{}`),
		"a redirect": redirecting(pinged.Listener.Addr().String())} {
		if err := h.Ping(ctx, addr); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("%s: a ping: %v", name, err)
		}
	}
	if err := h.Ping(ctx, pinged.Listener.Addr().String()); err != nil {
		t.Fatalf("a ping answered: %v", err)
	}

	// A call whose context ends, before it is sent or while it waits, ends
	// with it, though the owner would answer.
	ended, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := h.Terminal(ended, good, OwnerTerminal{}); !errors.Is(err, context.Canceled) {
		t.Fatalf("a call whose context had ended: %v", err)
	}
	got := make(chan struct{})
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body) // so the server sees the caller go
		close(got)
		<-r.Context().Done()
	}))
	defer slow.Close()
	waiting, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		select {
		case <-got:
			cancel()
		case <-waiting.Done():
		}
	}()
	if _, err := h.Terminal(waiting, slow.Listener.Addr().String(), OwnerTerminal{}); !errors.Is(err, context.Canceled) {
		t.Fatalf("a call whose context ended while it waited: %v", err)
	}
	bubble.Test(t, func(t *testing.T) {
		started := make(chan struct{})
		abort := make(chan struct{})
		openAbort := sync.OnceFunc(func() { close(abort) })
		defer openAbort()
		rt := roundTripFunc(func(req *http.Request) (*http.Response, error) {
			close(started)
			select {
			case <-req.Context().Done():
				return nil, req.Context().Err()
			case <-abort:
				return nil, errors.New("aborted")
			}
		})
		hc := HTTPOwners{Client: &http.Client{Timeout: time.Minute, Transport: rt}, Scheme: "http"}
		wctx, wcancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		finished := make(chan struct{})
		go func() {
			defer close(finished)
			_, err := hc.Terminal(wctx, "owner-a:80", OwnerTerminal{})
			done <- err
		}()
		defer func() { <-finished }()
		defer openAbort()
		defer wcancel()
		synctest.Wait()
		select {
		case <-started:
		default:
			t.Fatal("controlled call did not reach transport")
		}
		began := time.Now()
		wcancel()
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, context.Canceled) {
				t.Fatalf("a call whose context ended while it waited: %v", err)
			}
		default:
			t.Fatal("a call whose context ended did not return promptly")
		}
		if took := time.Since(began); took != 0 {
			t.Fatalf("a call whose context ended returned after %v, want 0", took)
		}
	})

	// A call whose context ends as the answer's body ends.
	ending, cancel := context.WithCancel(ctx)
	defer cancel()
	c := HTTPOwners{Client: &http.Client{Timeout: time.Minute, Transport: endingAt{cancel}}, Scheme: "http"}
	if _, err := c.Terminal(ending, good, OwnerTerminal{}); !errors.Is(err, context.Canceled) {
		t.Fatalf("a call whose context ended at its answer's end: %v", err)
	}
	ending, cancel = context.WithCancel(ctx)
	defer cancel()
	c = HTTPOwners{Client: &http.Client{Timeout: time.Minute, Transport: endingAt{cancel}}, Scheme: "http"}
	if err := c.Ping(ending, pinged.Listener.Addr().String()); !errors.Is(err, context.Canceled) {
		t.Fatalf("a ping whose context ended at its answer's end: %v", err)
	}
}

// endingAt is a transport that ends the call's context once the answer's
// body has been read to its end.
type endingAt struct{ cancel context.CancelFunc }

func (e endingAt) RoundTrip(req *http.Request) (*http.Response, error) {
	resp, err := http.DefaultTransport.RoundTrip(req)
	if err == nil {
		resp.Body = endingBody{resp.Body, e.cancel}
	}
	return resp, err
}

type endingBody struct {
	io.ReadCloser
	cancel context.CancelFunc
}

func (b endingBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if errors.Is(err, io.EOF) {
		b.cancel()
	}
	return n, err
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

// refusing is a transport that cannot reach one address.
type refusing struct{ addr string }

func (r refusing) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Host == r.addr {
		return nil, fmt.Errorf("%s is cut off", r.addr)
	}
	return http.DefaultTransport.RoundTrip(req)
}

// TestAPeerRelaysOverTheNetwork: a front door cut off from an owner sends
// its terminal through a peer that reaches it, over the network; when the
// peer cannot reach the owner either, the terminal goes to the drain log.
func TestAPeerRelaysOverTheNetwork(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		mesh := &meshTransport{handlers: map[string]http.Handler{}}
		client := &http.Client{Transport: mesh}
		b := newMeshNode(t, mesh, "node-b:8080", true, client, nil)
		gw := Gateway{Client: client, Base: b.url}
		req := AuthorizeOf{Workspace: "ws-1", Request: "r", Estimate: 40, Boot: []byte("boot")}
		got, err := gw.Authorize(ctx, req)
		if err != nil {
			t.Fatal(err)
		}
		if got.Status == Busy {
			synctest.Wait()
			if got, err = gw.Authorize(ctx, req); err != nil {
				t.Fatal(err)
			}
		}
		if got.Status != Admitted {
			t.Fatalf("the authorize at b: %+v", got)
		}
		c := newMeshNode(t, mesh, "node-c:8080", false, client, nil)
		cutOff := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{b.addr: true}}}
		x := newMeshNode(t, mesh, "node-x:8080", false, cutOff, HTTPPeers{Client: client, Scheme: "http"})
		x.door.cfg.Members = fakeMembers{owners(x.addr, b.addr, c.addr)}
		if won := x.door.Settle(ctx, settle(got.Envelope)); !reflect.DeepEqual(won, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
			t.Fatalf("a settle relayed through c: %+v", won)
		}
		if len(x.store.appended) != 0 {
			t.Fatalf("appended %+v", x.store.appended)
		}
		c.door.cfg.Owners = HTTPOwners{Client: cutOff, Scheme: "http"}
		if ans, err := (HTTPPeers{Client: client, Scheme: "http"}).Terminal(ctx, c.addr, b.addr,
			OwnerTerminal{Lease: "l", Auth: "a", Kind: record.Refund}); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("a relay whose peer cannot reach the owner: %+v %v", ans, err)
		}
		if rec := x.door.Refund(ctx, RefundOf{Envelope: got.Envelope, Money: []byte("{}")}); rec.Status != Recorded ||
			len(x.store.appended) != 1 {
			t.Fatalf("a refund no one delivers: %+v, appended %+v", rec, x.store.appended)
		}
	})

	// Exercise HTTPPeers (terminal and heartbeat) over real TCP sockets so
	// scheme and host:port addressing are verified against net/http.
	ctx := context.Background()
	wantDeadline := start.Add(30 * time.Second)
	ownerMux := http.NewServeMux()
	ownerMux.HandleFunc("POST /owner/terminal", func(w http.ResponseWriter, r *http.Request) {
		var req OwnerTerminal
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(OwnerTerminalAnswer{Status: Won, Kind: req.Kind, Charge: req.Charge})
	})
	ownerMux.HandleFunc("POST /owner/heartbeat", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(HeartbeatAnswer{Status: Accepted, Deadline: wantDeadline})
	})
	ownerSrv := httptest.NewServer(ownerMux)
	t.Cleanup(ownerSrv.Close)
	ownerAddr := ownerSrv.Listener.Addr().String()
	peer := newNode(t, false, &http.Client{Timeout: time.Minute}, nil)
	peer.door.cfg.OwnerWait = time.Minute
	cutOff := &http.Client{Timeout: time.Minute, Transport: refusing{ownerAddr}}
	x := newNode(t, false, cutOff, HTTPPeers{Client: &http.Client{Timeout: time.Minute}, Scheme: "http"})
	x.door.cfg.OwnerWait, x.door.cfg.PeerWait, x.door.cfg.PublishWait = time.Minute, time.Minute, time.Minute
	x.door.cfg.Members = fakeMembers{owners(x.addr, ownerAddr, peer.addr)}
	sealed := sealedAt(t, ownerAddr, "lease-1", "gwa-1")
	if won := x.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(won, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
		t.Fatalf("a socket-relayed settle: %+v", won)
	}
	if hb := x.door.Heartbeat(ctx, HeartbeatOf{Envelope: sealed, GatewaySeq: 1, Hash: hash("h1"),
		Basis: []byte("terms")}); hb.Status != Accepted || !hb.Deadline.Equal(wantDeadline) {
		t.Fatalf("a socket-relayed heartbeat: %+v", hb)
	}
}

// TestTheHandlerTakesOnlyItsJSON: a request that is not one JSON value of
// its kind is refused, and a node without an owner serves no owner's part.
func TestTheHandlerTakesOnlyItsJSON(t *testing.T) {
	n := newNode(t, false, nil, nil)
	for _, c := range []struct {
		method, path, body string
		want               int
	}{
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30=","Extra":1}`, http.StatusBadRequest},
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30="} {}`, http.StatusBadRequest},
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30="}]`, http.StatusBadRequest},
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30="}}`, http.StatusBadRequest},
		{"POST", "/v1/refund", `null`, http.StatusBadRequest},
		{"POST", "/v1/refund", ``, http.StatusBadRequest},
		{"POST", "/v1/refund", `{"Envelope":` + strings.Repeat(" ", maxBody) + `"x"}`, http.StatusBadRequest},
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30="}` + strings.Repeat(" ", maxBody), http.StatusBadRequest},
		{"GET", "/v1/refund", ``, http.StatusMethodNotAllowed},
		{"GET", "/owner/ping", ``, http.StatusNotFound},
		{"POST", "/v1/refund", `{"Envelope":"x","Money":"e30="}`, http.StatusOK},
	} {
		req, err := http.NewRequest(c.method, n.srv.URL+c.path, strings.NewReader(c.body))
		if err != nil {
			t.Fatal(err)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != c.want {
			t.Fatalf("%s %s %.40q: %d, want %d", c.method, c.path, c.body, resp.StatusCode, c.want)
		}
	}
}

// TestABodyPastItsBoundIsAnsweredAtOnce: a request whose body goes past the
// bound is answered 400 without the server waiting for the rest of it.
func TestABodyPastItsBoundIsAnsweredAtOnce(t *testing.T) {
	n := newNode(t, false, nil, nil)
	conn, err := net.Dial("tcp", n.addr)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	fmt.Fprintf(conn, "POST /v1/refund HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\n"+
		"Content-Length: %d\r\n\r\n", n.addr, maxBody+2)
	if _, err := conn.Write(bytes.Repeat([]byte(" "), maxBody+1)); err != nil {
		t.Fatal(err)
	}
	if err := conn.SetReadDeadline(time.Now().Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil || !strings.HasPrefix(line, "HTTP/1.1 400") {
		t.Fatalf("the answer to a body past its bound, its last byte not sent: %q %v", line, err)
	}
}

// TestARequestCutShortOrLeftStartsNothing: a request whose body ends before
// its length is not dispatched: a refund whose owner no one reaches appends
// nothing. Nor is one whose caller has gone by the time it is read: an
// owner's authorize admits nothing.
func TestARequestCutShortOrLeftStartsNothing(t *testing.T) {
	n := newNode(t, false, nil, nil)
	body := fmt.Sprintf(`{"Envelope":%q,"Money":"e30="}`, sealedAt(t, "127.0.0.1:1", "lease-1", "gwa-1"))
	appends := func() int {
		k := 0
		for _, e := range n.store.ev.all() {
			if strings.HasPrefix(e, "append ") {
				k++
			}
		}
		return k
	}
	// send sends the refund with a length; cut, the client then closes its
	// side, so the body ends before the length.
	send := func(length int, cut bool) {
		t.Helper()
		conn, err := net.Dial("tcp", n.addr)
		if err != nil {
			t.Fatal(err)
		}
		defer conn.Close()
		fmt.Fprintf(conn, "POST /v1/refund HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\n"+
			"Content-Length: %d\r\nConnection: close\r\n\r\n%s", n.addr, length, body)
		if cut {
			if err := conn.(*net.TCPConn).CloseWrite(); err != nil {
				t.Fatal(err)
			}
		}
		_, _ = io.ReadAll(conn)
	}
	send(len(body)+10, true)
	if k := appends(); k != 0 {
		t.Fatalf("a request cut short appended %d times", k)
	}
	send(len(body), false)
	if k := appends(); k != 1 {
		t.Fatalf("the whole request appended %d times", k)
	}

	bubble.Test(t, func(t *testing.T) {
		m := newLocal(t)
		h := Handler(nil, m.local)
		authorize := func(ctx context.Context) OwnerAdmitted {
			t.Helper()
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, httptest.NewRequest("POST", "/owner/authorize",
				strings.NewReader(`{"Workspace":"ws-1","Shard":0,"Estimate":7,"Boot":"Ym9vdA=="}`)).WithContext(ctx))
			var got OwnerAdmitted
			_ = json.Unmarshal(rec.Body.Bytes(), &got)
			return got
		}
		// The first authorize asks for the shard's lease.
		got := authorize(context.Background())
		if got.Status == Busy {
			synctest.Wait()
			got = authorize(context.Background())
		}
		if got.Status != Admitted {
			t.Fatalf("no lease came to admit: %+v", got)
		}
		before := m.held(t)
		gone, cancel := context.WithCancel(context.Background())
		cancel()
		authorize(gone)
		if held := m.held(t); held != before {
			t.Fatalf("an authorize whose caller had gone: held %d, before %d", held, before)
		}
		if got := authorize(context.Background()); got.Status != Admitted || m.held(t) != before+7 {
			t.Fatalf("an authorize whose caller waits: %+v, held %d, before %d", got, m.held(t), before)
		}
	})
}

// TestAuthorizeOverHTTPIncludesLease verifies that /v1/authorize includes the
// Lease field in its JSON response for an admitted request, omits it on a
// non-admitted answer, is ignored by permissive JSON decoders (production
// Python), and is rejected by Go's real front door answer decoder (readOne,
// which sets DisallowUnknownFields in http.go) when decoding into a pre-Lease
// struct: an older Go client such as the load generator rejects Lease and
// therefore takes the same release pin as the nodes.
func TestAuthorizeOverHTTPIncludesLease(t *testing.T) {
	ctx := context.Background()
	leaseID := "abcdefghijklmnopqrstuv"
	sealed, err := Seal(key, Envelope{
		Auth: "gwa-http-1", Workspace: "ws-1", Lease: leaseID, Owner: "node-a",
		Estimate: 40, EndOfLife: start.Add(time.Hour),
	})
	if err != nil {
		t.Fatal(err)
	}
	f := newDoor(t, 1)
	f.door.cfg.OwnerWait = time.Minute
	f.owners.admitted[0] = OwnerAdmitted{Status: Admitted, Envelope: sealed, EndOfLife: start.Add(time.Hour)}
	srv := httptest.NewServer(Handler(f.door, nil))
	t.Cleanup(srv.Close)

	reqBody := `{"Workspace":"ws-1","Request":"req-http-1","Estimate":40,"Stream":false,"Boot":"Ym9vdA=="}`
	resp, err := http.Post(srv.URL+"/v1/authorize", "application/json", strings.NewReader(reqBody))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d: %s", resp.StatusCode, raw)
	}

	var rawMap map[string]any
	if err := json.Unmarshal(raw, &rawMap); err != nil {
		t.Fatal(err)
	}
	if rawMap["Lease"] != leaseID {
		t.Fatalf("wire JSON Lease = %v, want %q (%s)", rawMap["Lease"], leaseID, raw)
	}

	// Production Python decodes JSON permissively and ignores unknown fields.
	type preLeaseAuthorized struct {
		Status    Status
		Envelope  string
		EndOfLife time.Time
	}
	var permissive preLeaseAuthorized
	if err := json.Unmarshal(raw, &permissive); err != nil {
		t.Fatalf("permissive decode (Python-like): %v", err)
	}
	if permissive.Status != Admitted || permissive.Envelope != sealed || !permissive.EndOfLife.Equal(start.Add(time.Hour)) {
		t.Fatalf("permissive decode got %+v", permissive)
	}

	// Go clients (frontdoor.Gateway, used by the load generator) decode the
	// front door's answer with readOne (DisallowUnknownFields in http.go), so
	// an older Go client without Lease rejects an admitted answer carrying it.
	var olderGo preLeaseAuthorized
	if err := readOne(bytes.NewReader(raw), &olderGo); err == nil {
		t.Fatalf("readOne with DisallowUnknownFields unexpectedly accepted unknown Lease field: %+v", olderGo)
	}

	// Gateway client decodes Lease too.
	gw := Gateway{Client: &http.Client{Timeout: time.Minute}, Base: srv.URL}
	got, err := gw.Authorize(ctx, AuthorizeOf{Workspace: "ws-1", Request: "req-http-2", Estimate: 40, Boot: []byte("boot")})
	if err != nil || got.Status != Admitted || got.Lease != leaseID {
		t.Fatalf("Gateway.Authorize: %+v %v, want Lease %q", got, err, leaseID)
	}

	// Non-admitted response omits Lease on the wire, so even an older Go
	// client's DisallowUnknownFields decoder accepts it.
	f.owners.admitted[0] = OwnerAdmitted{Status: Busy}
	resp2, err := http.Post(srv.URL+"/v1/authorize", "application/json", strings.NewReader(reqBody))
	if err != nil {
		t.Fatal(err)
	}
	defer resp2.Body.Close()
	raw2, err := io.ReadAll(resp2.Body)
	if err != nil {
		t.Fatal(err)
	}
	var rawMap2 map[string]any
	if err := json.Unmarshal(raw2, &rawMap2); err != nil {
		t.Fatal(err)
	}
	if _, present := rawMap2["Lease"]; present {
		t.Fatalf("non-admitted response carried Lease: %s", raw2)
	}
	var olderGoBusy preLeaseAuthorized
	if err := readOne(bytes.NewReader(raw2), &olderGoBusy); err != nil || olderGoBusy.Status != Busy {
		t.Fatalf("readOne on non-admitted answer: %+v %v", olderGoBusy, err)
	}
}
