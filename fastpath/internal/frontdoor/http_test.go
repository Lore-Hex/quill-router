package frontdoor

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strconv"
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

const (
	doorAuthTestToken = "test-internal-gateway-token"
	// Pinned in tests/test_fastpath_frontdoor.py as well so Go and Python cannot drift apart.
	doorAuthTestCredential = "dd57132c35b632e042c99e964bcb13ad695d6d6f60b610da56ff542651743faf"
)

func TestDoorCredentialMatchesPythonVector(t *testing.T) {
	if got := DoorCredential(doorAuthTestToken); got != doorAuthTestCredential {
		t.Fatalf("DoorCredential(%q) = %q, want %q", doorAuthTestToken, got, doorAuthTestCredential)
	}
	if got := DoorCredential(""); got != "" {
		t.Fatalf("DoorCredential(\"\") = %q, want empty", got)
	}
	if DoorCredential(doorAuthTestToken) == doorAuthTestToken {
		t.Fatal("credential must not equal the raw gateway token")
	}
}

// handlerMuxPatterns parses http.go and extracts every pattern registered on
// the ServeMux inside Handler so adding a route without a test decision fails.
func handlerMuxPatterns(t *testing.T) []string {
	t.Helper()
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "http.go", nil, 0)
	if err != nil {
		t.Fatalf("parse http.go: %v", err)
	}
	var handlerDecl *ast.FuncDecl
	for _, decl := range file.Decls {
		if fn, ok := decl.(*ast.FuncDecl); ok && fn.Recv == nil && fn.Name.Name == "Handler" {
			handlerDecl = fn
			break
		}
	}
	if handlerDecl == nil || handlerDecl.Body == nil {
		t.Fatal("Handler declaration not found in http.go")
	}
	var patterns []string
	ast.Inspect(handlerDecl.Body, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		sel, ok := call.Fun.(*ast.SelectorExpr)
		if !ok || (sel.Sel.Name != "HandleFunc" && sel.Sel.Name != "Handle") {
			return true
		}
		if len(call.Args) < 1 {
			t.Fatalf("mux.%s call without pattern argument", sel.Sel.Name)
		}
		lit, ok := call.Args[0].(*ast.BasicLit)
		if !ok || lit.Kind != token.STRING {
			t.Fatalf("mux.%s pattern must be a string literal", sel.Sel.Name)
		}
		pattern, err := strconv.Unquote(lit.Value)
		if err != nil {
			t.Fatalf("unquote pattern %s: %v", lit.Value, err)
		}
		patterns = append(patterns, pattern)
		return true
	})
	slices.Sort(patterns)
	return patterns
}

func TestDoorAuthRoutesFromMux(t *testing.T) {
	type routeDecision struct {
		pattern     string
		method      string
		path        string
		body        string
		requireAuth bool
		wantStatus  int
	}
	routes := []routeDecision{
		{"POST /v1/authorize", http.MethodPost, "/v1/authorize",
			`{"Workspace":"ws-1","Request":"r","Estimate":40,"Stream":false,"Boot":"Ym9vdA=="}`, true, http.StatusOK},
		{"POST /v1/heartbeat", http.MethodPost, "/v1/heartbeat",
			`{"Envelope":"bad","GatewaySeq":1,"Usage":0,"Running":0}`, true, http.StatusOK},
		{"POST /v1/settle", http.MethodPost, "/v1/settle",
			`{"Envelope":"bad","Charge":1,"Full":"e30=","Money":"e30="}`, true, http.StatusOK},
		{"POST /v1/refund", http.MethodPost, "/v1/refund",
			`{"Envelope":"bad","Money":"e30="}`, true, http.StatusOK},
		{"POST /v1/disposition", http.MethodPost, "/v1/disposition",
			`{"Envelope":"bad"}`, true, http.StatusOK},
		{"POST /peer/heartbeat", http.MethodPost, "/peer/heartbeat",
			`{"Owner":"node-a:8080","Request":{"Lease":"l","Auth":"a","GatewaySeq":1,"Usage":0,"Running":0}}`,
			true, http.StatusOK},
		{"POST /peer/terminal", http.MethodPost, "/peer/terminal",
			`{"Owner":"node-a:8080","Request":{"Lease":"l","Auth":"a","Kind":"refund"}}`, true, http.StatusOK},
		{"POST /owner/authorize", http.MethodPost, "/owner/authorize",
			`{"Workspace":"ws-1","Shard":0,"Estimate":40,"Stream":false,"Boot":"Ym9vdA=="}`, true, http.StatusOK},
		{"POST /owner/heartbeat", http.MethodPost, "/owner/heartbeat",
			`{"Lease":"l","Auth":"a","GatewaySeq":1,"Usage":0,"Running":0}`, true, http.StatusOK},
		{"POST /owner/terminal", http.MethodPost, "/owner/terminal",
			`{"Lease":"l","Auth":"a","Kind":"refund"}`, true, http.StatusOK},
		{"POST /owner/decided", http.MethodPost, "/owner/decided",
			`{"Lease":"l","Auth":"a"}`, true, http.StatusOK},
		{"GET /owner/ping", http.MethodGet, "/owner/ping", "", false, http.StatusNoContent},
	}

	gotPatterns := handlerMuxPatterns(t)
	wantPatterns := make([]string, 0, len(routes))
	wantFixedPaths := map[string]bool{}
	for _, r := range routes {
		wantPatterns = append(wantPatterns, r.pattern)
		if r.requireAuth {
			wantFixedPaths[r.path] = true
		}
	}
	slices.Sort(wantPatterns)
	if !slices.Equal(gotPatterns, wantPatterns) {
		t.Fatalf("Handler mux routes = %v, decision table = %v", gotPatterns, wantPatterns)
	}
	if !reflect.DeepEqual(doorAuthPaths, wantFixedPaths) {
		t.Fatalf("doorAuthPaths = %v, want %v", doorAuthPaths, wantFixedPaths)
	}

	cred := DoorCredential(doorAuthTestToken)
	wrong := strings.Repeat("0", 64)
	auth, err := NewDoorAuth(DoorAuthRequire, cred)
	if err != nil {
		t.Fatal(err)
	}
	mesh := &meshTransport{handlers: map[string]http.Handler{}}
	client := &http.Client{Transport: mesh}
	n := initNode(t, "node-a:8080", "http://node-a:8080", true, client, nil, 0)
	n.door.cfg.Owners = HTTPOwners{Client: client, Scheme: "http", Credential: cred}
	h := HandlerWithAuth(n.door, n.local, auth)
	mesh.handlers[n.addr] = h

	cases := []struct {
		name    string
		headers []string
		valid   bool
	}{
		{"absent", nil, false},
		{"empty", []string{""}, false},
		{"wrong", []string{wrong}, false},
		{"two_valid", []string{cred, cred}, false},
		{"two_mixed", []string{cred, wrong}, false},
		{"valid", []string{cred}, true},
	}
	for _, r := range routes {
		for _, c := range cases {
			req := httptest.NewRequest(r.method, "http://node-a:8080"+r.path, strings.NewReader(r.body))
			for _, v := range c.headers {
				req.Header.Add(DoorHeader, v)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if r.requireAuth && !c.valid {
				if rec.Code != http.StatusUnauthorized || rec.Body.String() != "{}" {
					t.Errorf("%s (%s): got %d %q, want 401 {}", r.pattern, c.name, rec.Code, rec.Body.String())
				}
				if ct := rec.Header().Get("Content-Type"); ct != "application/json" {
					t.Errorf("%s (%s): Content-Type = %q, want application/json", r.pattern, c.name, ct)
				}
				continue
			}
			if rec.Code != r.wantStatus {
				t.Errorf("%s (%s): got %d %q, want %d", r.pattern, c.name, rec.Code, rec.Body.String(), r.wantStatus)
			}
		}
	}

	// Non-GET /owner/ping and percent-encoded /owner%2fping are not exempt.
	for _, bad := range []struct{ method, target string }{
		{http.MethodPost, "http://node-a:8080/owner/ping"},
		{http.MethodHead, "http://node-a:8080/owner/ping"},
		{http.MethodGet, "http://node-a:8080/owner%2fping"},
	} {
		req := httptest.NewRequest(bad.method, bad.target, nil)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized || rec.Body.String() != "{}" {
			t.Errorf("%s %s without header: got %d %q, want 401 {}", bad.method, bad.target, rec.Code, rec.Body.String())
		}
	}
}

type failOnReadBody struct{ t *testing.T }

func (b failOnReadBody) Read([]byte) (int, error) {
	b.t.Error("request body was read before 401 refusal")
	return 0, errors.New("body read forbidden")
}

func (b failOnReadBody) Close() error { return nil }

func TestDoorAuthRequireReadsNoBodyAndRunsNoHandler(t *testing.T) {
	cred := DoorCredential(doorAuthTestToken)
	auth, err := NewDoorAuth(DoorAuthRequire, cred)
	if err != nil {
		t.Fatal(err)
	}
	innerRan := false
	wrapped := auth.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		innerRan = true
		_, _ = io.ReadAll(r.Body)
		w.WriteHeader(http.StatusOK)
	}))
	f := newDoor(t, 1)
	lf := newLocal(t)
	realHandler := HandlerWithAuth(f.door, lf.local, auth)

	for _, hdrs := range [][]string{nil, {""}, {strings.Repeat("f", 64)}, {cred, cred}} {
		for _, path := range []string{"/v1/settle", "/owner/terminal", "/peer/terminal"} {
			for _, h := range []http.Handler{wrapped, realHandler} {
				req := httptest.NewRequest(http.MethodPost, "http://node-a:8080"+path, failOnReadBody{t})
				for _, v := range hdrs {
					req.Header.Add(DoorHeader, v)
				}
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, req)
				if rec.Code != http.StatusUnauthorized || rec.Body.String() != "{}" {
					t.Fatalf("path %s hdrs %v: got %d %q, want 401 {}", path, hdrs, rec.Code, rec.Body.String())
				}
			}
		}
	}
	if innerRan {
		t.Fatal("wrapped handler ran on unauthenticated request in require mode")
	}
}

func TestDoorAuthOffAndCountAnswerByteForByte(t *testing.T) {
	cred := DoorCredential(doorAuthTestToken)
	authOff, err := NewDoorAuth(DoorAuthOff, "")
	if err != nil {
		t.Fatal(err)
	}
	authCount, err := NewDoorAuth(DoorAuthCount, cred)
	if err != nil {
		t.Fatal(err)
	}
	makeNode := func(auth *DoorAuth) http.Handler {
		mesh := &meshTransport{handlers: map[string]http.Handler{}}
		n := initNode(t, "node-a:8080", "http://node-a:8080", true, &http.Client{Transport: mesh}, nil, 0)
		if auth == nil {
			return Handler(n.door, n.local)
		}
		return HandlerWithAuth(n.door, n.local, auth)
	}
	baseH := makeNode(nil)
	offH := makeNode(authOff)
	countH := makeNode(authCount)

	requests := []struct {
		method, path, body string
		headers            []string
	}{
		{http.MethodPost, "/v1/refund", `{"Envelope":"bad","Money":"e30="}`, nil},
		{http.MethodPost, "/v1/refund", `{"Envelope":"bad","Money":"e30="}`, []string{strings.Repeat("1", 64)}},
		{http.MethodPost, "/v1/refund", `{"Envelope":"bad","Money":"e30="}`, []string{cred}},
		{http.MethodPost, "/v1/settle", `not json`, nil},
		{http.MethodGet, "/v1/refund", ``, nil},
		{http.MethodPost, "/v1/unknown", `{}`, nil},
		{http.MethodGet, "/owner/ping", ``, nil},
	}
	call := func(h http.Handler, method, path, body string, headers []string) (int, http.Header, []byte) {
		req := httptest.NewRequest(method, "http://node-a:8080"+path, strings.NewReader(body))
		for _, v := range headers {
			req.Header.Add(DoorHeader, v)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Code, rec.Header().Clone(), slices.Clone(rec.Body.Bytes())
	}
	for _, r := range requests {
		baseCode, baseHdr, baseBody := call(baseH, r.method, r.path, r.body, r.headers)
		for name, h := range map[string]http.Handler{"off": offH, "count": countH} {
			code, hdr, body := call(h, r.method, r.path, r.body, r.headers)
			if code != baseCode || !reflect.DeepEqual(hdr, baseHdr) || !bytes.Equal(body, baseBody) {
				t.Fatalf("%s on %s %s hdrs=%v:\ngot  %d %v %q\nwant %d %v %q",
					name, r.method, r.path, r.headers, code, hdr, body, baseCode, baseHdr, baseBody)
			}
		}
	}
}

func TestDoorAuthCountsAndLine(t *testing.T) {
	if _, err := NewDoorAuth("bogus", doorAuthTestCredential); err == nil {
		t.Fatal("unknown mode was accepted")
	}
	for _, mode := range []DoorAuthMode{DoorAuthCount, DoorAuthRequire} {
		if _, err := NewDoorAuth(mode, ""); err == nil {
			t.Fatalf("mode %q accepted empty credential", mode)
		}
	}

	cred := DoorCredential(doorAuthTestToken)
	secretWrong := "wrong-secret-header-value-must-not-appear"
	secretBody := `{"secret":"body-must-not-appear"}`

	for _, mode := range []DoorAuthMode{DoorAuthCount, DoorAuthRequire} {
		auth, err := NewDoorAuth(mode, cred)
		if err != nil {
			t.Fatal(err)
		}
		if got := DoorAuthLine(auth.Mode(), auth.TakeTally()); got != "" {
			t.Fatalf("%s empty tally = %q, want empty", mode, got)
		}
		h := auth.Wrap(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
		}))
		send := func(method, path string, headers ...string) {
			req := httptest.NewRequest(method, "http://10.99.88.77:8080"+path, strings.NewReader(secretBody))
			req.RemoteAddr = "10.99.88.77:54321"
			for _, v := range headers {
				req.Header.Add(DoorHeader, v)
			}
			h.ServeHTTP(httptest.NewRecorder(), req)
		}

		// Three absent forms on /v1/settle: missing, empty, and two headers.
		send(http.MethodPost, "/v1/settle")
		send(http.MethodPost, "/v1/settle", "")
		send(http.MethodPost, "/v1/settle", cred, cred)
		// Valid header and GET /owner/ping are never counted.
		send(http.MethodPost, "/v1/settle", cred)
		send(http.MethodGet, "/owner/ping")

		wantSingle := fmt.Sprintf(`fastpath.door_unauthenticated mode=%s counts={"/v1/settle":{"absent":3,"wrong":0}}`, mode)
		gotSingle := DoorAuthLine(auth.Mode(), auth.TakeTally())
		if gotSingle != wantSingle {
			t.Fatalf("%s single path line:\ngot  %s\nwant %s", mode, gotSingle, wantSingle)
		}
		// TakeTally resets counts so a quiet period writes nothing.
		if again := DoorAuthLine(auth.Mode(), auth.TakeTally()); again != "" {
			t.Fatalf("%s second TakeTally = %q, want empty", mode, again)
		}

		// Multiple fixed paths plus arbitrary unknown paths bucketed into "other".
		send(http.MethodPost, "/v1/authorize", secretWrong)
		send(http.MethodPost, "/owner/terminal")
		send(http.MethodPost, "/owner/terminal", secretWrong)
		send(http.MethodPost, "/unknown/path/1")
		send(http.MethodPost, "/unknown/path/2", secretWrong)
		send(http.MethodPost, "/owner/ping")

		gotMulti := DoorAuthLine(auth.Mode(), auth.TakeTally())
		wantMulti := fmt.Sprintf(
			`fastpath.door_unauthenticated mode=%s counts={"/owner/terminal":{"absent":1,"wrong":1},"/v1/authorize":{"absent":0,"wrong":1},"other":{"absent":2,"wrong":1}}`,
			mode,
		)
		if gotMulti != wantMulti {
			t.Fatalf("%s multi path line:\ngot  %s\nwant %s", mode, gotMulti, wantMulti)
		}
		for _, forbidden := range []string{"10.99.88.77", secretWrong, "body-must-not-appear", cred, "/unknown/path"} {
			if strings.Contains(gotMulti, forbidden) {
				t.Fatalf("%s line leaked %q: %s", mode, forbidden, gotMulti)
			}
		}
	}
}

func TestGoClientsSendDoorCredentialAndReturnErrUnreachableOn401(t *testing.T) {
	ctx := context.Background()
	cred := DoorCredential(doorAuthTestToken)

	type clientCall struct {
		name string
		path string
		call func(client *http.Client, credential string) error
	}
	calls := []clientCall{
		{"HTTPOwners.Authorize", "/owner/authorize", func(c *http.Client, cred string) error {
			_, err := (HTTPOwners{Client: c, Scheme: "http", Credential: cred}).Authorize(ctx, "node:8080", OwnerAuthorize{})
			return err
		}},
		{"HTTPOwners.Heartbeat", "/owner/heartbeat", func(c *http.Client, cred string) error {
			_, err := (HTTPOwners{Client: c, Scheme: "http", Credential: cred}).Heartbeat(ctx, "node:8080", OwnerHeartbeat{})
			return err
		}},
		{"HTTPOwners.Terminal", "/owner/terminal", func(c *http.Client, cred string) error {
			_, err := (HTTPOwners{Client: c, Scheme: "http", Credential: cred}).Terminal(ctx, "node:8080", OwnerTerminal{})
			return err
		}},
		{"HTTPOwners.Decided", "/owner/decided", func(c *http.Client, cred string) error {
			_, err := (HTTPOwners{Client: c, Scheme: "http", Credential: cred}).Decided(ctx, "node:8080", OwnerDecided{})
			return err
		}},
		{"HTTPOwners.Ping", "/owner/ping", func(c *http.Client, cred string) error {
			return (HTTPOwners{Client: c, Scheme: "http", Credential: cred}).Ping(ctx, "node:8080")
		}},
		{"HTTPPeers.Heartbeat", "/peer/heartbeat", func(c *http.Client, cred string) error {
			_, err := (HTTPPeers{Client: c, Scheme: "http", Credential: cred}).Heartbeat(ctx, "peer:8080", "owner:8080", OwnerHeartbeat{})
			return err
		}},
		{"HTTPPeers.Terminal", "/peer/terminal", func(c *http.Client, cred string) error {
			_, err := (HTTPPeers{Client: c, Scheme: "http", Credential: cred}).Terminal(ctx, "peer:8080", "owner:8080", OwnerTerminal{})
			return err
		}},
		{"Gateway.Authorize", "/v1/authorize", func(c *http.Client, cred string) error {
			_, err := (Gateway{Client: c, Base: "http://door:8080", Credential: cred}).Authorize(ctx, AuthorizeOf{})
			return err
		}},
		{"Gateway.Heartbeat", "/v1/heartbeat", func(c *http.Client, cred string) error {
			_, err := (Gateway{Client: c, Base: "http://door:8080", Credential: cred}).Heartbeat(ctx, HeartbeatOf{})
			return err
		}},
		{"Gateway.Settle", "/v1/settle", func(c *http.Client, cred string) error {
			_, err := (Gateway{Client: c, Base: "http://door:8080", Credential: cred}).Settle(ctx, SettleOf{})
			return err
		}},
		{"Gateway.Refund", "/v1/refund", func(c *http.Client, cred string) error {
			_, err := (Gateway{Client: c, Base: "http://door:8080", Credential: cred}).Refund(ctx, RefundOf{})
			return err
		}},
		{"Gateway.Disposition", "/v1/disposition", func(c *http.Client, cred string) error {
			_, err := (Gateway{Client: c, Base: "http://door:8080", Credential: cred}).Disposition(ctx, DispositionOf{})
			return err
		}},
	}

	for _, tc := range calls {
		for _, sendCred := range []string{cred, ""} {
			var gotPath string
			var gotValues []string
			c := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
				gotPath = req.URL.Path
				gotValues = slices.Clone(req.Header.Values(DoorHeader))
				if req.URL.Path == "/owner/ping" {
					return &http.Response{StatusCode: http.StatusNoContent, Body: io.NopCloser(strings.NewReader(""))}, nil
				}
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": []string{"application/json"}},
					Body:       io.NopCloser(strings.NewReader(`{"Status":"invalid"}`)),
				}, nil
			})}
			if err := tc.call(c, sendCred); err != nil {
				t.Fatalf("%s (cred set=%v): unexpected error: %v", tc.name, sendCred != "", err)
			}
			if gotPath != tc.path {
				t.Fatalf("%s: path = %q, want %q", tc.name, gotPath, tc.path)
			}
			var wantValues []string
			if sendCred != "" {
				wantValues = []string{sendCred}
			}
			if !slices.Equal(gotValues, wantValues) {
				t.Fatalf("%s (cred set=%v): %s = %v, want %v", tc.name, sendCred != "", DoorHeader, gotValues, wantValues)
			}
		}

		// Every client method returns ErrUnreachable on 401.
		c401 := &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusUnauthorized,
				Status:     "401 Unauthorized",
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(`{}`)),
			}, nil
		})}
		if err := tc.call(c401, cred); !errors.Is(err, ErrUnreachable) {
			t.Fatalf("%s on 401: got %v, want ErrUnreachable", tc.name, err)
		}
	}
}
