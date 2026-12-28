package edge

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/http/httputil"
	"net/textproto"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// with is the lines that begin with prefix (logLines is shadow_full_test.go's).
func (l *logLines) with(prefix string) []string {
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

// last is the last line logged, or "" for none.
func (l *logLines) last() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.lines) == 0 {
		return ""
	}
	return l.lines[len(l.lines)-1]
}

const (
	slowPrefix            = "fastpath edge pass slow: "
	countsPrefix          = "fastpath edge pass: "
	totalPrefix           = "fastpath edge pass total: "
	settleSlowPrefix      = "fastpath edge settle pass slow: "
	settleCountsPrefix    = "fastpath edge settle pass: "
	settleTotalPrefix     = "fastpath edge settle pass total: "
	heartbeatSlowPrefix   = "fastpath edge heartbeat pass slow: "
	heartbeatCountsPrefix = "fastpath edge heartbeat pass: "
	heartbeatTotalPrefix  = "fastpath edge heartbeat pass total: "
)

// timedOpts shape the timed harness's way to Python.
type timedOpts struct {
	tls bool
	// dialDelay holds each dial before it connects; firstReadDelay holds
	// the first read of each of Python's new connections once its bytes
	// arrive (a TLS ClientHello, with tls); pythonDelay holds Python's
	// answer.
	dialDelay, firstReadDelay, pythonDelay time.Duration
	// closed leaves nothing listening where Python was.
	closed bool
	// logf, when set, is the edge's log instead of the collected one.
	logf func(string, ...any)
}

// pipeListener is a net.Listener over net.Pipe so httptest servers and
// http.Transports run inside a synctest.Test bubble without real sockets.
type pipeListener struct {
	addr   net.Addr
	conns  chan net.Conn
	closed chan struct{}
	once   sync.Once
}

func newPipeListener(port int) *pipeListener {
	return &pipeListener{
		addr:   &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port},
		conns:  make(chan net.Conn),
		closed: make(chan struct{}),
	}
}

// pipeConn is one end of a pipe with a socket's addresses, which a log line
// must not name.
type pipeConn struct {
	net.Conn
	local, remote net.Addr
}

func (c pipeConn) LocalAddr() net.Addr  { return c.local }
func (c pipeConn) RemoteAddr() net.Addr { return c.remote }

func (l *pipeListener) Accept() (net.Conn, error) {
	select {
	case c := <-l.conns:
		return c, nil
	case <-l.closed:
		return nil, net.ErrClosed
	}
}

func (l *pipeListener) Close() error {
	l.once.Do(func() { close(l.closed) })
	return nil
}

func (l *pipeListener) Addr() net.Addr { return l.addr }

func (l *pipeListener) dial(ctx context.Context, network, addr string) (conn net.Conn, err error) {
	trace := httptrace.ContextClientTrace(ctx)
	if trace != nil && trace.ConnectStart != nil {
		trace.ConnectStart(network, addr)
	}
	defer func() {
		if trace != nil && trace.ConnectDone != nil {
			trace.ConnectDone(network, addr, err)
		}
	}()
	select {
	case <-l.closed:
		return nil, net.ErrClosed
	default:
	}
	client, server := net.Pipe()
	caller := &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 20000}
	select {
	case l.conns <- pipeConn{Conn: server, local: l.addr, remote: caller}:
		return pipeConn{Conn: client, local: caller, remote: l.addr}, nil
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

func newPipeServer(port int, useTLS bool, wrap func(net.Listener) net.Listener, handler http.Handler) (*httptest.Server, *pipeListener) {
	pl := newPipeListener(port)
	var ln net.Listener = pl
	if wrap != nil {
		ln = wrap(ln)
	}
	s := &httptest.Server{Listener: ln, Config: &http.Server{Handler: handler}}
	if useTLS {
		s.StartTLS()
	} else {
		s.Start()
	}
	return s, pl
}

type timedHarness struct {
	*harness
	client *http.Client
}

// newTimedHarness is newHarness with the edge's log collected and the way to
// Python shaped by o. Must be called inside a synctest.Test bubble.
func newTimedHarness(t *testing.T, o timedOpts) (*timedHarness, *logLines) {
	t.Helper()
	h := &harness{now: time.Date(2026, 11, 4, 16, 0, 0, 0, time.UTC)}
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	h.private = private
	h.boots = &boots{by: map[string]Boot{"boot-1": {Kid: "boot-1", PublicKey: public, Verified: true}}}
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":{"code":402}}`))
	}
	var wrap func(net.Listener) net.Listener
	if o.firstReadDelay > 0 {
		wrap = func(ln net.Listener) net.Listener { return slowFirstRead{Listener: ln, delay: o.firstReadDelay} }
	}
	upPort := 10001
	if o.tls {
		upPort = 10443
	}
	upstream, upPipe := newPipeServer(upPort, o.tls, wrap, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		if o.pythonDelay > 0 {
			time.Sleep(o.pythonDelay)
		}
		h.respond(w)
	}))
	h.upstream = upstream
	target, _ := url.Parse(upstream.URL)
	dialStop := make(chan struct{})
	transport := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
		if o.dialDelay > 0 {
			select {
			case <-time.After(o.dialDelay):
			case <-dialStop:
				return nil, net.ErrClosed
			case <-ctx.Done():
				return nil, ctx.Err()
			}
		}
		return upPipe.dial(ctx, network, addr)
	})
	transport.MaxIdleConnsPerHost = 16
	if o.tls {
		transport.TLSClientConfig = upstream.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
	}
	if o.closed {
		upstream.Close()
	}
	logs := &logLines{}
	logf := o.logf
	if logf == nil {
		logf = logs.logf
	}
	bubbleStart := time.Now()
	e, err := New(Config{Token: token, Upstream: target, Boots: h.boots, BootWait: 200 * time.Millisecond,
		Clock: func() time.Time { return h.clock().Add(time.Since(bubbleStart)) }, Transport: transport, Logf: logf})
	if err != nil {
		t.Fatal(err)
	}
	h.edge = e
	edgeServer, edgePipe := newPipeServer(10002, false, nil, e)
	h.server = edgeServer
	clientTransport := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
	t.Cleanup(upstream.Close)
	t.Cleanup(transport.CloseIdleConnections)
	t.Cleanup(e.FlushPasses)
	t.Cleanup(h.server.Close)
	t.Cleanup(func() { close(dialStop) })
	t.Cleanup(clientTransport.CloseIdleConnections)
	return &timedHarness{harness: h, client: &http.Client{Transport: clientTransport}}, logs
}

// slowFirstRead holds each accepted connection's first read once its bytes
// arrive.
type slowFirstRead struct {
	net.Listener
	delay time.Duration
}

func (l slowFirstRead) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &heldConn{Conn: c, delay: l.delay}, nil
}

type heldConn struct {
	net.Conn
	delay time.Duration
	once  sync.Once
}

// Read holds the first read after its bytes arrive. The transport runs the
// TLSHandshakeStart hooks before it sends the ClientHello, so the hold starts
// after the edge marks the handshake's start. Held from accept, it could
// start before that mark, while the handshake's goroutine waited to run.
func (c *heldConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	c.once.Do(func() { time.Sleep(c.delay) })
	return n, err
}

func (h *timedHarness) send(t *testing.T, method, path, body string, headers map[string]string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(method, h.server.URL+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := h.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resp.Body.Close() })
	return resp
}

func (h *timedHarness) signed(t *testing.T, kid, method, path, body string, extra map[string]string) *http.Response {
	t.Helper()
	headers := map[string]string{TokenHeader: token, BootHeader: h.header(kid, method, path, []byte(body))}
	for k, v := range extra {
		headers[k] = v
	}
	return h.send(t, method, path, body, headers)
}

// authorize sends one signed authorize and reads its answer whole.
func (h *timedHarness) authorize(t *testing.T) {
	t.Helper()
	resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
	_, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
}

// signedRequest is a signed authorize with the token, for a caller of its own.
func (h *timedHarness) signedRequest(t *testing.T, ctx context.Context) *http.Request {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+authorizePath,
		strings.NewReader(authorizeBody))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(TokenHeader, token)
	req.Header.Set(BootHeader, h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)))
	return req
}

// waitPasses waits for the bubble to settle (the proxy handler, connection
// return, and pass writer goroutine all durably blocked) and checks the
// expected pass count and slow-line count.
func waitPasses(t *testing.T, h *timedHarness, logs *logLines, passes int64, lines int) {
	t.Helper()
	synctest.Wait()
	if got := h.edge.PassCounts().Passes; got != passes {
		t.Fatalf("passes = %d, want %d", got, passes)
	}
	if got := logs.with(slowPrefix); len(got) != lines {
		t.Fatalf("slow lines = %d, want %d: %v", len(got), lines, got)
	}
}

var fieldPattern = regexp.MustCompile(`(\w+)=(\S+)`)

// fields reads a line's name=value pairs.
func fields(t *testing.T, line string) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, m := range fieldPattern.FindAllStringSubmatch(line, -1) {
		out[m[1]] = m[2]
	}
	return out
}

func ms(t *testing.T, f map[string]string, name string) int64 {
	t.Helper()
	v, err := strconv.ParseInt(f[name], 10, 64)
	if err != nil {
		t.Fatalf("%s=%q is not a whole number", name, f[name])
	}
	return v
}

func total(m map[string]int64) int64 {
	var n int64
	for _, v := range m {
		n += v
	}
	return n
}

func TestTheFirstPassDialsAndTheNextTakesItIdle(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1 // every pass gets its line, even at 0 ms of fake time
		h.authorize(t)
		waitPasses(t, h, logs, 1, 1)
		time.Sleep(17 * time.Millisecond)
		h.authorize(t)
		waitPasses(t, h, logs, 2, 2)

		got := logs.with(slowPrefix)
		first, second := fields(t, got[0]), fields(t, got[1])
		if first["connection"] != PassConnNew || first["status"] != "402" || first["aborted"] != "false" {
			t.Fatalf("first pass: %s", got[0])
		}
		if second["connection"] != PassConnIdle || second["status"] != "402" || ms(t, second, "idle_ms") != 17 {
			t.Fatalf("second pass: %s", got[1])
		}
		c := h.edge.PassCounts()
		if c.Connection[PassConnNew] != 1 || c.Connection[PassConnIdle] != 1 || total(c.Wait) != 1 || c.Slow != 2 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestEachLinesPhasesAddUpToItsTotal(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{pythonDelay: 30 * time.Millisecond})
		h.edge.passes.slow = 0
		h.authorize(t)
		waitPasses(t, h, logs, 1, 1)
		f := fields(t, logs.with(slowPrefix)[0])
		sum := ms(t, f, "edge_ms") + ms(t, f, "conn_ms") + ms(t, f, "write_ms") + ms(t, f, "python_ms") +
			ms(t, f, "response_ms")
		if all := ms(t, f, "total_ms"); sum != all || all != 30 {
			t.Fatalf("phases sum to %d ms, the total is %d: %v", sum, all, f)
		}
	})
}

func TestASlowDialIsTheConnPhase(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{dialDelay: 600 * time.Millisecond})
		h.edge.passes.slow = 400 * time.Millisecond
		h.authorize(t)
		waitPasses(t, h, logs, 1, 1)
		f := fields(t, logs.with(slowPrefix)[0])
		if f["phase"] != PassPhaseConn || f["connection"] != PassConnNew || ms(t, f, "conn_ms") != 600 {
			t.Fatalf("a slow dial: %v", f)
		}
		// The next pass takes the connection idle: fast, so counted, not logged.
		h.authorize(t)
		waitPasses(t, h, logs, 2, 1)
		c := h.edge.PassCounts()
		if c.Slow != 1 || c.SlowBy[PassPhaseConn] != 1 || c.Wait["le_1s"] != 1 || c.Connection[PassConnIdle] != 1 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestASlowTLSHandshakeIsTheConnPhaseAndItsTLS(t *testing.T) {
	for _, c := range []struct {
		name string
		// late holds the edge's TLSHandshakeStart mark that long. heldConn's
		// Read says why the server's hold still starts after the mark.
		late time.Duration
	}{{"on time", 0}, {"the handshake started late", 20 * time.Millisecond}} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, logs := newTimedHarness(t, timedOpts{tls: true, firstReadDelay: 150 * time.Millisecond})
				h.edge.passes.slow = 100 * time.Millisecond
				if c.late > 0 {
					transport := h.edge.proxy.Transport.(tracedTransport)
					transport.base = delayedHeaderHandoff{RoundTripper: transport.base, tlsStartDelay: c.late}
					h.edge.proxy.Transport = transport
				}
				h.authorize(t)
				waitPasses(t, h, logs, 1, 1)
				f := fields(t, logs.with(slowPrefix)[0])
				if f["phase"] != PassPhaseConn || ms(t, f, "tls_ms") != 150 || f["tls_errors"] != "0" || f["status"] != "402" {
					t.Fatalf("a slow handshake: %v", f)
				}
			})
		})
	}
}

func TestASlowPythonIsThePythonPhase(t *testing.T) {
	for _, c := range []struct {
		name string
		late bool
	}{{"on time", false}, {"the write marked late", true}} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, logs := newTimedHarness(t, timedOpts{})
				h.edge.passes.slow = 100 * time.Millisecond
				wait, respond := fromTheWritesEnd(t, h, c.late), h.respond
				h.respond = func(w http.ResponseWriter) {
					wait()
					time.Sleep(150 * time.Millisecond)
					respond(w)
				}
				h.authorize(t)
				waitPasses(t, h, logs, 1, 1)
				f := fields(t, logs.with(slowPrefix)[0])
				if f["phase"] != PassPhasePython || ms(t, f, "python_ms") != 150 {
					t.Fatalf("a slow Python: %v", f)
				}
				if counts := h.edge.PassCounts(); counts.SlowBy[PassPhasePython] != 1 {
					t.Fatalf("counts: %+v", counts)
				}
			})
		})
	}
}

func TestA1xxReachesTheCallerAndDoesNotEndThePythonPhase(t *testing.T) {
	for _, c := range []struct {
		name  string
		late  bool
		code  int
		added string
	}{
		{"on time", false, http.StatusEarlyHints, "le_5ms"},
		{"the write marked late", true, http.StatusEarlyHints, "le_25ms"},
		{"a 100 Continue", false, http.StatusContinue, "le_5ms"},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, logs := newTimedHarness(t, timedOpts{})
				h.edge.passes.slow = 0
				wait := fromTheWritesEnd(t, h, c.late)
				h.respond = func(w http.ResponseWriter) {
					wait()
					w.Header().Set("Link", "</x>; rel=preload")
					w.WriteHeader(c.code)
					time.Sleep(200 * time.Millisecond)
					w.Header().Del("Link")
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusPaymentRequired)
					_, _ = w.Write([]byte(`{"error":{"code":402}}`))
				}
				var hints atomic.Int32
				trace := &httptrace.ClientTrace{Got1xxResponse: func(code int, _ textproto.MIMEHeader) error {
					if code == c.code {
						hints.Add(1)
					}
					return nil
				}}
				resp, err := h.client.Do(h.signedRequest(t, httptrace.WithClientTrace(context.Background(), trace)))
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				waitPasses(t, h, logs, 1, 1)
				if hints.Load() != 1 || resp.StatusCode != http.StatusPaymentRequired {
					t.Fatalf("the 1xx or the 402 did not reach the caller: hints=%d status=%d", hints.Load(), resp.StatusCode)
				}
				// Python's work after its 1xx is Python's; the 1xx's quick
				// forward to the caller is the response's.
				f := fields(t, logs.with(slowPrefix)[0])
				if f["phase"] != PassPhasePython || ms(t, f, "python_ms") != 200 || ms(t, f, "response_ms") != 0 {
					t.Fatalf("Python's time after its 1xx: %v", f)
				}
				if counts := h.edge.PassCounts(); counts.Added[c.added] != 1 {
					t.Fatalf("counts after 1xx: %+v, want added[%s]=1", counts, c.added)
				}
			})
		})
	}
}

func TestAPythonNotReachedIsUnreachedWithNoConnection(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{closed: true})
		h.edge.passes.slow = -1
		resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
		if resp.StatusCode != http.StatusBadGateway {
			t.Fatalf("status %d, want the proxy's 502", resp.StatusCode)
		}
		waitPasses(t, h, logs, 1, 1)
		f := fields(t, logs.with(slowPrefix)[0])
		if f["status"] != "unreached" || f["connection"] != PassConnNone || ms(t, f, "connect_errors") < 1 {
			t.Fatalf("an unreached Python: %v", f)
		}
		if c := h.edge.PassCounts(); c.Connection[PassConnNone] != 1 || len(c.Wait) != 0 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

// TestAnAnswerThatBreaksOffOverTCPIsCountedAborted is the next test over real
// connections: the timed harness's are pipes.
func TestAnAnswerThatBreaksOffOverTCPIsCountedAborted(t *testing.T) {
	h := newHarness(t)
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Content-Length", "100")
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":`))
		w.(http.Flusher).Flush()
		panic(http.ErrAbortHandler) // the connection closes 91 bytes short
	}
	resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
	if body, err := io.ReadAll(resp.Body); err == nil {
		t.Fatalf("the caller read %q whole", body)
	}
	_ = resp.Body.Close()
	h.server.Close() // returns once the handler has, its pass counted
	h.edge.FlushPasses()
	if c := h.edge.PassCounts(); c.Passes != 1 || c.Aborted != 1 || c.Connection[PassConnNew] != 1 {
		t.Fatalf("counts: %+v", c)
	}
}

func TestAnAnswerThatBreaksOffIsCountedAborted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		h.respond = func(w http.ResponseWriter) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", "100")
			w.WriteHeader(http.StatusPaymentRequired)
			_, _ = w.Write([]byte(`{"error":`))
			w.(http.Flusher).Flush()
			panic(http.ErrAbortHandler) // the connection closes 91 bytes short
		}
		h.authorize(t)
		waitPasses(t, h, logs, 1, 1)
		f := fields(t, logs.with(slowPrefix)[0])
		if f["aborted"] != "true" || f["status"] != "402" {
			t.Fatalf("an answer that broke off: %v", f)
		}
		if c := h.edge.PassCounts(); c.Aborted != 1 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestACallerThatHangsUpMidAnswerIsCountedAborted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		release := make(chan struct{})
		defer close(release)
		h.respond = func(w http.ResponseWriter) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", "22")
			w.WriteHeader(http.StatusPaymentRequired)
			_, _ = w.Write([]byte(`{"error":`))
			w.(http.Flusher).Flush()
			<-release
			_, _ = w.Write([]byte(`{"code":402}}`))
		}
		resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
		_ = resp.Body.Close() // the caller hangs up with the answer half read
		waitPasses(t, h, logs, 1, 1)
		if c := h.edge.PassCounts(); c.Aborted != 1 {
			t.Fatalf("counts: %+v", c)
		}
		if f := fields(t, logs.with(slowPrefix)[0]); f["aborted"] != "true" {
			t.Fatalf("a caller that hung up: %v", f)
		}
	})
}

func TestAConnectionDialedForAnotherPassIsHanded(t *testing.T) {
	// A's caller gives up while A's dial is held; B arrives, finds no idle
	// connection, and is handed A's fresh one when it lands (the
	// transport's late binding: Reused but not WasIdle).
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{dialDelay: 800 * time.Millisecond})
		h.edge.passes.slow = 0
		ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
		defer cancel()
		if resp, err := h.client.Do(h.signedRequest(t, ctx)); err == nil {
			_ = resp.Body.Close()
			t.Fatal("A was answered")
		}
		waitPasses(t, h, logs, 1, 1)
		h.authorize(t)
		waitPasses(t, h, logs, 2, 2)
		b := fields(t, logs.with(slowPrefix)[1])
		if b["connection"] != PassConnHanded || ms(t, b, "conn_ms") != 700 {
			t.Fatalf("B, handed A's dial: %v", b)
		}
		c := h.edge.PassCounts()
		// A had no connection; B waited for one, and its wait is counted.
		if c.Connection[PassConnNone] != 1 || c.Connection[PassConnHanded] != 1 || total(c.Wait) != 1 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestTheHooksCountErrorsAndAFailedWriteKeepsItsTime(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		t0 := time.Now()
		p := &passTrace{arrived: t0, forwarded: t0}
		hooks := p.hooks()
		failed := errors.New("refused")
		hooks.DNSStart(httptrace.DNSStartInfo{})
		hooks.DNSDone(httptrace.DNSDoneInfo{Err: failed})
		// A dial over two addresses: the first refused, the second connects.
		// The dial spans the first start to the last end.
		hooks.ConnectStart("tcp", "[::1]:1")
		hooks.ConnectDone("tcp", "[::1]:1", failed)
		time.Sleep(10 * time.Millisecond)
		hooks.ConnectStart("tcp", "127.0.0.1:1")
		time.Sleep(10 * time.Millisecond)
		hooks.ConnectDone("tcp", "127.0.0.1:1", nil)
		hooks.TLSHandshakeStart()
		hooks.TLSHandshakeDone(tls.ConnectionState{}, nil)
		hooks.GotConn(httptrace.GotConnInfo{})
		hooks.WroteRequest(httptrace.WroteRequestInfo{Err: failed})
		s := p.phases(time.Now().Add(time.Second))
		if s.connection != PassConnNew || s.dnsErrors != 1 || s.connectErrors != 1 || s.tlsErrors != 0 ||
			s.writeErrors != 1 || s.connect != 20*time.Millisecond {
			t.Fatalf("errors and the dial's span: %+v", s)
		}
		// The write never ended: the rest is the write's, none Python's.
		if s.slowest != PassPhaseWrite || s.python != 0 || s.response != 0 || s.write != time.Second {
			t.Fatalf("a failed write: %+v", s)
		}
	})
}

func TestTheBranchesThatPassBeforeTheBootCheckAreTimed(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		// No boot header: passed unread, timed.
		resp := h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{TokenHeader: token})
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		waitPasses(t, h, logs, 1, 1)
		// A body past the bound: passed unchecked, timed.
		resp = h.send(t, http.MethodPost, authorizePath, strings.Repeat("a", maxBody+1),
			map[string]string{TokenHeader: token, BootHeader: "kid=boot-1,sig=x"})
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		waitPasses(t, h, logs, 2, 2)
	})
}

func TestAHookThatFiresLateRacesNothing(t *testing.T) {
	// A dial the transport keeps for its pool can report after the pass has
	// ended; run with -race, this fails without the trace's lock.
	p := &passTrace{arrived: time.Now(), forwarded: time.Now()}
	hooks := p.hooks()
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for range 200 {
			hooks.DNSStart(httptrace.DNSStartInfo{})
			hooks.DNSDone(httptrace.DNSDoneInfo{})
			hooks.ConnectStart("tcp", "127.0.0.1:1")
			hooks.ConnectDone("tcp", "127.0.0.1:1", nil)
			hooks.TLSHandshakeStart()
			hooks.TLSHandshakeDone(tls.ConnectionState{}, nil)
		}
	}()
	for range 200 {
		_ = p.phases(time.Now())
	}
	wg.Wait()
}

func TestASlowLogHoldsNoPass(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		logs := &logLines{}
		blocked := func(format string, args ...any) {
			<-release
			logs.logf(format, args...)
		}
		h, _ := newTimedHarness(t, timedOpts{logf: blocked})
		defer close(release)
		h.edge.passes.slow = -1
		h.edge.passes.out = make(chan string, 1)
		// The handlers' returns, which a log written on them would hold.
		returned := make(chan struct{}, 3)
		server, pl := newPipeServer(10003, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			h.edge.ServeHTTP(w, r)
			returned <- struct{}{}
		}))
		// Closed after the deferred release: Close waits for the handlers,
		// which a log written on them would hold until then.
		t.Cleanup(server.Close)
		h.server = server
		// A connection each, so a handler held by the log does not hold the
		// next request behind it.
		client := &http.Client{Timeout: time.Minute,
			Transport: &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: pl.dial}}
		atNoCost(t, "three passes with the log held", func() {
			for range 3 {
				resp, err := client.Do(h.signedRequest(t, context.Background()))
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
			}
			for range 3 {
				<-returned
			}
		})
		// One line is with the blocked writer, at most one in the queue, the
		// rest dropped.
		if c := h.edge.PassCounts(); c.Passes != 3 || c.Dropped < 1 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestFlushPassesWritesTheQueueThenTheLastPeriod(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		h.authorize(t)
		h.authorize(t)
		synctest.Wait()
		if got := h.edge.PassCounts().Passes; got != 2 {
			t.Fatalf("passes = %d, want 2", got)
		}
		h.edge.FlushPasses()
		// FlushPasses returns once every line is written: queued slow lines,
		// then the last period's counts, then each timer's last=1 totals line.
		if got := logs.with(slowPrefix); len(got) != 2 {
			t.Fatalf("slow lines: %v", got)
		}
		counts := logs.with(countsPrefix)
		totals := logs.with(totalPrefix)
		all := logs.with("")
		lastSlowIdx, countsIdx, totalIdx := -1, -1, -1
		for i, line := range all {
			switch {
			case strings.HasPrefix(line, slowPrefix):
				lastSlowIdx = i
			case strings.HasPrefix(line, countsPrefix):
				countsIdx = i
			case strings.HasPrefix(line, totalPrefix):
				totalIdx = i
			}
		}
		if len(counts) != 1 || fields(t, counts[0])["passes"] != "2" || len(totals) != 2 ||
			lastSlowIdx < 0 || countsIdx <= lastSlowIdx || totalIdx <= countsIdx ||
			!strings.Contains(totals[0], " last=0 ") || !strings.Contains(totals[0], `"passes":0`) ||
			!strings.Contains(totals[1], " last=1 ") || !strings.Contains(totals[1], `"passes":2`) {
			t.Fatalf("the last period's counts and totals: %v", all)
		}
		// A pass after it is still counted; its line is dropped.
		h.authorize(t)
		synctest.Wait()
		if c := h.edge.PassCounts(); c.Passes != 3 || c.Dropped != 1 {
			t.Fatalf("counts: %+v", c)
		}
		linesBefore := len(logs.with(""))
		h.edge.FlushPasses() // once is enough; again is nothing
		if got := logs.with(""); len(got) != linesBefore {
			t.Fatalf("second FlushPasses wrote lines: %v", got[linesBefore:])
		}
	})
}

func TestAPeriodsSlowLinesAreBoundedAndTheRestCounted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		h.edge.passes.lines = 2
		for range 5 {
			h.authorize(t)
		}
		waitPasses(t, h, logs, 5, 2)
		if c := h.edge.PassCounts(); c.Slow != 5 || c.Unlogged != 3 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestAPeriodsCountsAreWrittenByThePassAfterIt(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		logs := &logLines{}
		pt := newPassTimer(logs.logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		pt.slow = time.Hour // no slow lines
		t0 := time.Now()
		pass := func(at time.Duration) *passTrace {
			i := t0.Add(at)
			return &passTrace{arrived: i, forwarded: i, gotConn: i, wrote: i, headers: i, status: http.StatusOK,
				reused: true, wasIdle: true}
		}
		pt.observe(pass(0), t0.Add(10*time.Millisecond), false)
		pt.observe(pass(30*time.Second), t0.Add(30*time.Second), true)
		pt.mu.Lock()
		queued, writing := len(pt.out), pt.writing
		pt.mu.Unlock()
		if queued != 0 || writing {
			t.Fatal("a line was written inside the period")
		}
		pt.observe(pass(61*time.Second), t0.Add(61*time.Second), false)
		synctest.Wait()
		counts := logs.with(countsPrefix)
		if len(counts) != 1 {
			t.Fatalf("counts lines: %v", counts)
		}
		line := counts[0]
		f := fields(t, line)
		if f["passes"] != "2" || f["aborted"] != "1" || f["seconds"] != "60" || f["slow"] != "0" ||
			!strings.Contains(line, `connection={"idle":2}`) {
			t.Fatalf("the period's counts: %s", line)
		}
	})
}

func TestOnlyAnAuthorizeWithTheTokenIsTimed(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.slow = -1
		// Another path, signed and with the token, passes untimed.
		resp := h.signed(t, "boot-1", http.MethodPost, heartbeatPath, authorizeBody, nil)
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		// An authorize without the token passes as it is, untimed.
		resp = h.send(t, http.MethodPost, authorizePath, authorizeBody, nil)
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		// A timed one, so the untimed ones have had their time to be counted.
		h.authorize(t)
		waitPasses(t, h, logs, 1, 1)
		if c := h.edge.PassCounts(); c.Passes != 1 {
			t.Fatalf("counts: %+v", c)
		}
	})
}

func TestTheLinesNameNoRequest(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, logs := newTimedHarness(t, timedOpts{})
		h.edge.passes.every = time.Nanosecond // each pass ends the period before it
		h.edge.passes.slow = -1
		h.authorize(t)
		time.Sleep(time.Nanosecond)
		h.authorize(t)
		waitPasses(t, h, logs, 2, 2)
		if len(logs.with(countsPrefix)) != 1 {
			t.Fatalf("counts lines: %v", logs.with(countsPrefix))
		}
		h.edge.FlushPasses()
		upstream, _ := url.Parse(h.upstream.URL)
		edgeHost, _ := url.Parse(h.server.URL)
		allLines := append(logs.with(slowPrefix), logs.with(countsPrefix)...)
		allLines = append(allLines, logs.with(totalPrefix)...)
		allLines = append(allLines, logs.with(settleTotalPrefix)...)
		allLines = append(allLines, logs.with(heartbeatTotalPrefix)...)
		for _, line := range allLines {
			for _, secret := range []string{"lookup-1", "boot-1", token, "/internal", upstream.Host, upstream.Hostname(),
				edgeHost.Host, `"model"`} {
				if strings.Contains(line, secret) {
					t.Fatalf("%q names %q", line, secret)
				}
			}
		}
	})
}

func TestPhasesTellAPassApart(t *testing.T) {
	t0 := time.Date(2026, 11, 4, 16, 21, 40, 0, time.UTC)
	at := func(ms int) time.Time { return t0.Add(time.Duration(ms) * time.Millisecond) }
	for _, c := range []struct {
		name                                string
		p                                   *passTrace
		done                                time.Time
		edge, conn, write, python, response int
		slowest, connection                 string
	}{
		{"answered on an idle connection", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(3), wrote: at(4),
			headers: at(10), reused: true, wasIdle: true}, at(12), 1, 2, 1, 6, 2, PassPhasePython, PassConnIdle},
		{"handed a connection another pass put back", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(900),
			wrote: at(901), headers: at(905), reused: true}, at(906), 1, 899, 1, 4, 1, PassPhaseConn, PassConnHanded},
		{"no connection: the rest is conn's", &passTrace{arrived: at(0), forwarded: at(1)},
			at(3001), 1, 3000, 0, 0, 0, PassPhaseConn, PassConnNone},
		{"no final headers: the rest is Python's", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(2),
			wrote: at(3)}, at(2003), 1, 1, 1, 2000, 0, PassPhasePython, PassConnNew},
		{"a tie goes to the earlier phase", &passTrace{arrived: at(0), forwarded: at(5), gotConn: at(10), wrote: at(10),
			headers: at(12)}, at(14), 5, 5, 0, 2, 2, PassPhaseEdge, PassConnNew},
		{"a mark before the last is not an end", &passTrace{arrived: at(0), forwarded: at(2), gotConn: at(1)},
			at(9), 2, 7, 0, 0, 0, PassPhaseConn, PassConnNew},
		{"a write marked after the headers ended by them", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(2),
			wrote: at(11), headers: at(10)}, at(210), 1, 1, 8, 0, 200, PassPhaseResponse, PassConnNew},
		{"a write not yet marked ended by the headers", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(2),
			headers: at(10)}, at(210), 1, 1, 8, 0, 200, PassPhaseResponse, PassConnNew},
		{"a write that failed keeps the rest", &passTrace{arrived: at(0), forwarded: at(1), gotConn: at(2),
			headers: at(10), writeErrors: 1}, at(210), 1, 1, 208, 0, 0, PassPhaseWrite, PassConnNew},
		{"a 1xx forward inside Python's time is the response's", &passTrace{arrived: at(0), forwarded: at(1),
			gotConn: at(2), wrote: at(4), headers: at(100), interims: []interval{{at(6), at(56)}}},
			at(102), 1, 1, 2, 46, 52, PassPhaseResponse, PassConnNew},
		{"a 1xx forward before the write's end is the write's", &passTrace{arrived: at(0), forwarded: at(1),
			gotConn: at(2), wrote: at(10), headers: at(30), interims: []interval{{at(5), at(8)}}},
			at(32), 1, 1, 8, 20, 2, PassPhasePython, PassConnNew},
		{"a 1xx forward still going at the end is the response's", &passTrace{arrived: at(0), forwarded: at(1),
			gotConn: at(2), wrote: at(4), interimFrom: at(10)}, at(1010), 1, 1, 2, 6, 1000, PassPhaseResponse, PassConnNew},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := c.p.phases(c.done)
			got := []time.Duration{s.edge, s.conn, s.write, s.python, s.response}
			want := []int{c.edge, c.conn, c.write, c.python, c.response}
			for i := range got {
				if got[i] != time.Duration(want[i])*time.Millisecond {
					t.Fatalf("phases %v, want %v ms", got, want)
				}
			}
			if s.slowest != c.slowest || s.connection != c.connection || s.total != c.done.Sub(t0) {
				t.Fatalf("slowest %q connection %q total %v", s.slowest, s.connection, s.total)
			}
		})
	}
}

func TestAWaitForAConnectionIsBucketedAtTheSYNRetries(t *testing.T) {
	for took, want := range map[time.Duration]string{
		10 * time.Millisecond:           "le_10ms",
		11 * time.Millisecond:           "le_100ms",
		100 * time.Millisecond:          "le_100ms",
		101 * time.Millisecond:          "le_1s",
		time.Second:                     "le_1s",
		1200 * time.Millisecond:         "le_2s",
		2 * time.Second:                 "le_2s",
		2*time.Second + time.Nanosecond: "gt_2s",
		3050 * time.Millisecond:         "gt_2s",
	} {
		if got := waitBucket(took); got != want {
			t.Fatalf("waitBucket(%v) = %q, want %q", took, got, want)
		}
	}
}

// idlePass is a pass answered on an idle connection, all its marks at at.
func idlePass(at time.Time) *passTrace {
	return &passTrace{arrived: at, forwarded: at, gotConn: at, wrote: at, headers: at, reused: true, wasIdle: true}
}

func TestFlushPassesDrainsABacklogThenWritesTheCounts(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		var releaseOnce sync.Once
		unblock := func() { releaseOnce.Do(func() { close(release) }) }
		defer unblock()
		logs := &logLines{}
		// The counts and totals are not held: a flush that gives the writer up
		// is done as soon as it has logged them.
		held := func(format string, args ...any) {
			line := fmt.Sprintf(format, args...)
			if !strings.HasPrefix(line, countsPrefix) && !strings.HasPrefix(line, totalPrefix) {
				<-release
			}
			logs.logf(format, args...)
		}
		pt := newPassTimer(held, time.Now, "0123456789abcdef", 0, time.Hour)
		pt.slow = -1
		for range 5 {
			pt.observe(idlePass(time.Now()), time.Now(), false)
		}
		e := &Edge{passes: pt}
		flushed := make(chan struct{})
		go func() {
			e.FlushPasses()
			close(flushed)
		}()
		stillHeld(t, flushed, "FlushPasses returned with the writer held and lines queued")
		unblock()
		atOnce(t, flushed, "FlushPasses did not return once the writer was released")
		all := logs.with("")
		if got := logs.with(slowPrefix); len(got) != 5 || len(all) != 8 ||
			!strings.HasPrefix(all[5], countsPrefix) ||
			!strings.HasPrefix(all[6], totalPrefix) || !strings.Contains(all[6], " last=0 ") ||
			!strings.HasPrefix(all[7], totalPrefix) || !strings.Contains(all[7], " last=1 ") {
			t.Fatalf("after the flush: %v", all)
		}
	})
}

// delayedHeaderHandoff is the edge's base transport, with its hooks running
// before the edge's own.
type delayedHeaderHandoff struct {
	http.RoundTripper
	delay time.Duration
	// wroteAfter, when set, holds the transport's WroteRequest hook until it
	// is closed, as a write goroutine scheduled late does.
	wroteAfter <-chan struct{}
	// wroteDelay holds the transport's WroteRequest hook that long before the
	// edge marks the write phase's end.
	wroteDelay time.Duration
	// tlsStartDelay holds the TLSHandshakeStart hook that long, as a
	// handshake goroutine scheduled late does.
	tlsStartDelay time.Duration
}

func (d delayedHeaderHandoff) RoundTrip(r *http.Request) (*http.Response, error) {
	trace := &httptrace.ClientTrace{}
	if d.wroteAfter != nil || d.wroteDelay > 0 {
		trace.WroteRequest = func(httptrace.WroteRequestInfo) {
			if d.wroteDelay > 0 {
				time.Sleep(d.wroteDelay)
			}
			if d.wroteAfter != nil {
				select {
				case <-d.wroteAfter:
				case <-r.Context().Done():
				}
			}
		}
	}
	if d.tlsStartDelay > 0 {
		trace.TLSHandshakeStart = func() { time.Sleep(d.tlsStartDelay) }
	}
	if trace.WroteRequest != nil || trace.TLSHandshakeStart != nil {
		r = r.WithContext(httptrace.WithClientTrace(r.Context(), trace))
	}
	resp, err := d.RoundTripper.RoundTrip(r)
	if err == nil && d.delay > 0 {
		time.Sleep(d.delay)
	}
	return resp, err
}

// afterTheEdge is the edge's tracedTransport with a fresh trace's hooks
// running after the edge's own, so a test can see a mark the edge has made.
type afterTheEdge struct {
	http.RoundTripper
	trace func() *httptrace.ClientTrace
}

func (a afterTheEdge) RoundTrip(r *http.Request) (*http.Response, error) {
	return a.RoundTripper.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), a.trace())))
}

// fromTheWritesEnd returns a wait for the start of h.respond, so that
// Python's delay starts once the edge has marked its write's end, as
// TestAnAnswerSlowOnItsWayBackIsTheResponsePhase starts its delay once the
// edge has the headers. The transport runs the WroteRequest hook on its write
// goroutine when Request.write returns. By then the request can already be on
// the connection: the proxy's body wrapper makes the transport flush the
// headers first and copy the body straight through, so Python can read the
// request before the hook runs. A delay from that read lost a millisecond to
// the write phase on CI (write_ms:1 python_ms:149). With late, the edge's mark
// itself is held until 20 ms after Python has read the request. For a test of
// one pass.
func fromTheWritesEnd(t *testing.T, h *timedHarness, late bool) (wait func()) {
	t.Helper()
	release, marked := make(chan struct{}), make(chan struct{})
	var markedOnce, releasedOnce sync.Once
	t.Cleanup(func() { releasedOnce.Do(func() { close(release) }) })
	if late {
		transport := h.edge.proxy.Transport.(tracedTransport)
		transport.base = delayedHeaderHandoff{RoundTripper: transport.base, wroteAfter: release}
		h.edge.proxy.Transport = transport
	}
	h.edge.proxy.Transport = afterTheEdge{RoundTripper: h.edge.proxy.Transport, trace: func() *httptrace.ClientTrace {
		return &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) {
			markedOnce.Do(func() { close(marked) })
		}}
	}}
	return func() {
		if late {
			time.AfterFunc(20*time.Millisecond, func() { releasedOnce.Do(func() { close(release) }) })
		}
		select {
		case <-marked:
		case <-time.After(time.Minute):
			t.Error("the edge did not mark its write's end")
		}
	}
}

func TestAnAnswerSlowOnItsWayBackIsTheResponsePhase(t *testing.T) {
	for _, c := range []struct {
		name      string
		delay     time.Duration
		lateWrote bool
	}{{"0s", 0, false}, {"100ms", 100 * time.Millisecond, false}, {"the write marked after the headers", 0, true}} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, logs := newTimedHarness(t, timedOpts{})
				h.edge.passes.slow = 0
				headersReceived := make(chan struct{})
				wroteRelease := make(chan struct{})
				var wroteOnce sync.Once
				releaseWrote := func() { wroteOnce.Do(func() { close(wroteRelease) }) }
				t.Cleanup(releaseWrote)
				handoff := delayedHeaderHandoff{delay: c.delay}
				if c.lateWrote {
					handoff.wroteAfter = wroteRelease
				}
				transport := h.edge.proxy.Transport.(tracedTransport)
				handoff.RoundTripper = transport.base
				transport.base = handoff
				h.edge.proxy.Transport = transport
				modifyResponse := h.edge.proxy.ModifyResponse
				h.edge.proxy.ModifyResponse = func(resp *http.Response) error {
					if err := modifyResponse(resp); err != nil {
						return err
					}
					close(headersReceived)
					return nil
				}
				h.respond = func(w http.ResponseWriter) {
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("Content-Length", "22")
					w.WriteHeader(http.StatusPaymentRequired)
					w.(http.Flusher).Flush()
					// Start the body delay after the proxy marks its final headers,
					// not while the transport may still be handing them back.
					select {
					case <-headersReceived:
					case <-time.After(time.Minute):
						t.Error("the proxy did not receive the final headers")
						return
					}
					if c.lateWrote {
						// Release WroteRequest at a strictly later fake instant
						// so headers.Before(wrote) is true, then finish the 200 ms.
						time.Sleep(50 * time.Millisecond)
						releaseWrote()
						time.Sleep(150 * time.Millisecond)
					} else {
						time.Sleep(200 * time.Millisecond)
					}
					_, _ = w.Write([]byte(`{"error":{"code":402}}`))
				}
				h.authorize(t)
				waitPasses(t, h, logs, 1, 1)
				f := fields(t, logs.with(slowPrefix)[0])
				if f["phase"] != PassPhaseResponse || ms(t, f, "response_ms") != 200 ||
					ms(t, f, "python_ms") != c.delay.Milliseconds() {
					t.Fatalf("an answer slow on its way back: %v", f)
				}
			})
		})
	}
}

// fieldOrder returns the name=value field names in the order they appear on line.
func fieldOrder(t *testing.T, line string) []string {
	t.Helper()
	var names []string
	for _, m := range fieldPattern.FindAllStringSubmatch(line, -1) {
		names = append(names, m[1])
	}
	return names
}

func TestAddedBucketsAtBoundariesAndOrder(t *testing.T) {
	// Check every bucket boundary and one nanosecond past each.
	for _, tc := range []struct {
		took time.Duration
		want string
	}{
		{0, "le_5ms"},
		{5 * time.Millisecond, "le_5ms"},
		{5*time.Millisecond + time.Nanosecond, "le_10ms"},
		{10 * time.Millisecond, "le_10ms"},
		{10*time.Millisecond + time.Nanosecond, "le_25ms"},
		{25 * time.Millisecond, "le_25ms"},
		{25*time.Millisecond + time.Nanosecond, "le_50ms"},
		{50 * time.Millisecond, "le_50ms"},
		{50*time.Millisecond + time.Nanosecond, "le_100ms"},
		{100 * time.Millisecond, "le_100ms"},
		{100*time.Millisecond + time.Nanosecond, "le_250ms"},
		{250 * time.Millisecond, "le_250ms"},
		{250*time.Millisecond + time.Nanosecond, "le_1s"},
		{time.Second, "le_1s"},
		{time.Second + time.Nanosecond, "gt_1s"},
		{2 * time.Second, "gt_1s"},
	} {
		if got := addedBucket(tc.took); got != tc.want {
			t.Fatalf("addedBucket(%v) = %q, want %q", tc.took, got, tc.want)
		}
	}

	// All three timers subtract python from total, count every pass in one
	// bucket, and write added after dropped in bucket order, omitting empty
	// buckets.
	for _, kind := range []struct {
		name   string
		prefix string
		make   func(func(string, ...any), func() time.Time, string, int64, time.Duration) *passTimer
	}{
		{"authorize", countsPrefix, newPassTimer},
		{"settle", settleCountsPrefix, newSettlePassTimer},
		{"heartbeat", heartbeatCountsPrefix, newHeartbeatPassTimer},
	} {
		t.Run(kind.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				logs := &logLines{}
				pt := kind.make(logs.logf, time.Now, "0123456789abcdef", 0, time.Minute)
				pt.slow = time.Hour
				t0 := time.Now()
				// splitAdded puts non-zero fake time into edge, conn, write and
				// response summing to added, with python in between, so total
				// falls in gt_1s while omitting any non-Python phase lowers
				// added into an earlier bucket.
				splitAdded := func(start time.Time, added, python time.Duration) (*passTrace, time.Time) {
					e := added / 4
					c := added / 4
					w := added / 4
					r := added - e - c - w
					t1 := start.Add(e)
					t2 := t1.Add(c)
					t3 := t2.Add(w)
					t4 := t3.Add(python)
					return &passTrace{
						arrived:   start,
						forwarded: t1,
						gotConn:   t2,
						wrote:     t3,
						headers:   t4,
						reused:    true,
						wasIdle:   true,
					}, t4.Add(r)
				}
				python := 2 * time.Second
				samples := []time.Duration{
					5 * time.Millisecond,
					5*time.Millisecond + time.Nanosecond,
					10 * time.Millisecond,
					10*time.Millisecond + time.Nanosecond,
					25 * time.Millisecond,
					25*time.Millisecond + time.Nanosecond,
					50 * time.Millisecond,
					50*time.Millisecond + time.Nanosecond,
					100 * time.Millisecond,
					100*time.Millisecond + time.Nanosecond,
					250 * time.Millisecond,
					250*time.Millisecond + time.Nanosecond,
					time.Second,
					time.Second + time.Nanosecond,
				}
				for _, added := range samples {
					p, done := splitAdded(t0, added, python)
					pt.observe(p, done, false)
				}
				// A failed connection has no python phase, so all 170 ms is
				// added (le_250ms), distinct from 0 (le_5ms) and edge alone (le_25ms).
				unreached := &passTrace{arrived: t0, forwarded: t0.Add(20 * time.Millisecond)}
				pt.observe(unreached, t0.Add(170*time.Millisecond), false)
				// An aborted pass still subtracts python: 60 ms added (le_100ms)
				// is distinct from total 2060 ms (gt_1s) and from leaving out
				// write 45 ms (le_50ms).
				aborted := &passTrace{
					arrived:   t0,
					forwarded: t0.Add(5 * time.Millisecond),
					gotConn:   t0.Add(15 * time.Millisecond),
					wrote:     t0.Add(30 * time.Millisecond),
					headers:   t0.Add(30*time.Millisecond + python),
					status:    http.StatusOK,
					reused:    true,
					wasIdle:   true,
				}
				pt.observe(aborted, t0.Add(60*time.Millisecond+python), true)

				// Trigger the first period's counts line, then put only two buckets in
				// the second period to verify empty buckets are omitted.
				t1 := t0.Add(time.Minute + time.Second)
				p1, d1 := splitAdded(t1, 10*time.Millisecond, python)
				pt.observe(p1, d1, false)
				p2, d2 := splitAdded(t1, 2*time.Second, python)
				pt.observe(p2, d2, false)
				pt.flush()

				lines := logs.with(kind.prefix)
				if len(lines) != 2 {
					t.Fatalf("counts lines = %d, want 2: %v", len(lines), lines)
				}
				wantOrder := []string{"seconds", "passes", "aborted", "connection", "conn_wait", "slow",
					"slow_by_phase", "unlogged", "dropped", "added"}
				if gotOrder := fieldOrder(t, lines[0]); !slices.Equal(gotOrder, wantOrder) {
					t.Fatalf("field order = %v, want %v (line: %s)", gotOrder, wantOrder, lines[0])
				}
				wantAdded := `{"le_5ms":1,"le_10ms":2,"le_25ms":2,"le_50ms":2,"le_100ms":3,"le_250ms":3,"le_1s":2,"gt_1s":1}`
				wantLine := kind.prefix + `seconds=61 passes=16 aborted=1 connection={"idle":15,"none":1} conn_wait={} ` +
					`slow=0 slow_by_phase={} unlogged=0 dropped=0 added=` + wantAdded
				if lines[0] != wantLine {
					t.Fatalf("period 1:\n got: %s\nwant: %s", lines[0], wantLine)
				}
				f0 := fields(t, lines[0])
				if f0["passes"] != "16" || f0["added"] != wantAdded {
					t.Fatalf("period 1: %s (want added=%s)", lines[0], wantAdded)
				}
				var parsed map[string]int64
				if err := json.Unmarshal([]byte(f0["added"]), &parsed); err != nil {
					t.Fatalf("added is not valid JSON: %v (%s)", err, f0["added"])
				}
				if total(parsed) != 16 {
					t.Fatalf("sum(added) = %d, want 16 (%v)", total(parsed), parsed)
				}
				f1 := fields(t, lines[1])
				wantSparse := `{"le_10ms":1,"gt_1s":1}`
				if f1["passes"] != "2" || f1["added"] != wantSparse {
					t.Fatalf("period 2: %s (want added=%s)", lines[1], wantSparse)
				}
				c := pt.counts()
				if c.Passes != 18 || total(c.Added) != 18 || c.Added["le_10ms"] != 3 ||
					c.Added["le_100ms"] != 3 || c.Added["le_250ms"] != 3 || c.Added["gt_1s"] != 2 {
					t.Fatalf("total counts: %+v", c)
				}
			})
		})
	}
}

func TestSettlePassedIsCountedApartFromAuthorize(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	t.Run("every settle pass path counts in settle timer only", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, func(cfg *Config) { cfg.Settles.AtOnce = 1 }, nil, nil)
			expectPasses := func(step string, want int64) {
				t.Helper()
				synctest.Wait()
				if got := h.edge.SettlePassCounts().Passes; got != want {
					t.Fatalf("%s: settle passes = %d, want %d", step, got, want)
				}
				if got := h.edge.PassCounts().Passes; got != 0 {
					t.Fatalf("%s: authorize passes = %d, want 0", step, got)
				}
			}

			// 1. Comparison-only streamed body via settleBodyTap.
			resp, _ := h.post(t, base.Body, nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("comparison-only settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("comparison-only streamed", 1)

			// 2. Comparison-only empty body.
			resp, _ = h.post(t, "", nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("empty settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("comparison-only empty", 2)

			// 3. Busy path (slot == nil): hold the single comparison slot.
			if !h.edge.settles.acquire() {
				t.Fatal("failed to hold comparison slot")
			}
			resp, _ = h.post(t, base.Body, nil)
			h.edge.settles.release()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("busy settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("busy slot", 3)

			// 4. Declared Content-Length over maxBody.
			resp, _ = h.post(t, strings.Repeat("x", maxBody+1), nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("oversized Content-Length settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("oversized Content-Length", 4)

			// 5. Fall-through: older wire (no X-TR-Settlement-Mode).
			resp, _ = h.post(t, base.Body, map[string]string{settlementModeHeader: ""})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("older wire settle: %d", resp.StatusCode)
			}
			expectPasses("older wire fall-through", 5)

			// 6. Fall-through: signed settle with boot header.
			sig := ed25519.Sign(h.bootPriv, Digest(http.MethodPost, settlePath, []byte(base.Body)))
			bootHdr := "kid=boot-1,sig=" + base64.RawURLEncoding.EncodeToString(sig)
			resp, _ = h.post(t, base.Body, map[string]string{BootHeader: bootHdr})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("boot-signed settle: %d", resp.StatusCode)
			}
			expectPasses("boot-signed fall-through", 6)

			// 7. Fall-through: no settle rules in policy.
			savedPol := h.edge.policy.policy()
			noRules := *savedPol.policy
			noRules.FastpathEdgeSettles = nil
			h.edge.policy.current.Store(&heldPolicy{policy: &noRules, claims: savedPol.claims})
			resp, _ = h.post(t, base.Body, nil)
			h.edge.policy.current.Store(savedPol)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("no-rules settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("no-rules fall-through", 7)

			// Switch to answering mode for the answering-path forward branches.
			ansPol := *savedPol.policy
			ansRules := *savedPol.policy.FastpathEdgeSettles
			ws := []string{base.Row.WorkspaceID}
			ansRules.AnswerWorkspaces = &ws
			ansPol.FastpathEdgeSettles = &ansRules
			h.edge.policy.current.Store(&heldPolicy{policy: &ansPol, claims: savedPol.claims})

			// 8. Answering path: chunked body over maxBody (len(body) > maxBody).
			bigReq, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath,
				io.NopCloser(strings.NewReader(strings.Repeat("y", maxBody+1))))
			if err != nil {
				t.Fatal(err)
			}
			bigReq.Header.Set(TokenHeader, token)
			bigReq.Header.Set("Content-Type", "application/json")
			bigReq.Header.Set(settlementModeHeader, "async-v1")
			if res := h.doRequest(bigReq); res.err != nil || res.resp.StatusCode != http.StatusOK {
				t.Fatalf("chunked oversized settle: %+v", res)
			}
			h.waitInflight()
			expectPasses("chunked oversized answering path", 8)

			// 9. Answering path: owner does not win (won == nil -> forwardSettle).
			origSettle := h.admitter.settleFn
			h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{Status: frontdoor.Busy}, "busy"
			}
			resp, _ = h.post(t, base.Body, nil)
			h.admitter.settleFn = origSettle
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("owner-busy settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("owner-busy answering path", 9)

			// 10. Answering path: workspace outside AnswerWorkspaces (forwardSettle with job).
			otherWS := []string{"other-workspace"}
			otherRules := ansRules
			otherRules.AnswerWorkspaces = &otherWS
			otherPol := ansPol
			otherPol.FastpathEdgeSettles = &otherRules
			h.edge.policy.current.Store(&heldPolicy{policy: &otherPol, claims: savedPol.claims})
			resp, _ = h.post(t, base.Body, nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("non-answering-workspace settle: %d", resp.StatusCode)
			}
			h.waitInflight()
			expectPasses("non-answering workspace", 10)

			// 11. Answering path: policy expires while the body is read
			// (!hp.freshAt(at) -> forwardSettle), matching settle_test.go.
			expiry := savedPol.claims.NotAfter
			if expiry >= base.Settle.Expires {
				t.Fatalf("policy expiry %d must precede ticket expiry %d", expiry, base.Settle.Expires)
			}
			h.edge.policy.current.Store(&heldPolicy{policy: &ansPol, claims: savedPol.claims})
			origClock := h.clock.now()
			h.clock.set(time.Unix(expiry-1, 900_000_000).UTC())
			h.edge.settles.mu.Lock()
			noRulesBefore := h.edge.settles.period.wires[wireNoRules]
			h.edge.settles.mu.Unlock()
			settleCallsBefore, _ := h.admitter.counts()

			pr, pw := io.Pipe()
			staleReq, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
			if err != nil {
				t.Fatal(err)
			}
			staleReq.ContentLength = -1
			staleReq.Header.Set(TokenHeader, token)
			staleReq.Header.Set("Content-Type", "application/json")
			staleReq.Header.Set(settlementModeHeader, "async-v1")
			staleDone := make(chan postResult, 1)
			go func() {
				staleDone <- h.doRequest(staleReq)
			}()
			mid := len(base.Body) / 2
			if _, err := pw.Write([]byte(base.Body[:mid])); err != nil {
				t.Fatal(err)
			}
			synctest.Wait()
			// Expire the policy before the rest of the body arrives.
			h.clock.set(time.Unix(expiry, 100_000_000).UTC())
			if _, err := pw.Write([]byte(base.Body[mid:])); err != nil {
				t.Fatal(err)
			}
			_ = pw.Close()
			staleRes := <-staleDone
			h.clock.set(origClock)
			if staleRes.err != nil || staleRes.resp.StatusCode != http.StatusOK {
				t.Fatalf("stale-policy settle: %+v", staleRes)
			}
			h.waitInflight()
			h.edge.settles.mu.Lock()
			noRulesAfter := h.edge.settles.period.wires[wireNoRules]
			h.edge.settles.mu.Unlock()
			settleCallsAfter, _ := h.admitter.counts()
			if noRulesAfter != noRulesBefore || settleCallsAfter != settleCallsBefore {
				t.Fatalf("stale-policy branch not taken: no_rules %d->%d admitter %d->%d",
					noRulesBefore, noRulesAfter, settleCallsBefore, settleCallsAfter)
			}
			expectPasses("stale-policy answering path", 11)

			// Send one authorize so both timers flush their own counts line.
			authReq, err := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
			if err != nil {
				t.Fatal(err)
			}
			authReq.Header.Set(TokenHeader, token)
			if res := h.doRequest(authReq); res.err != nil {
				t.Fatal(res.err)
			}
			synctest.Wait()
			h.edge.FlushPasses()

			if got := h.edge.SettlePassCounts().Passes; got != 11 {
				t.Fatalf("settle passes after authorize = %d, want 11", got)
			}
			if got := h.edge.PassCounts().Passes; got != 1 {
				t.Fatalf("authorize passes = %d, want 1", got)
			}
			settleLines := h.logs.with(settleCountsPrefix)
			authLines := h.logs.with(countsPrefix)
			if len(settleLines) != 1 || len(authLines) != 1 {
				t.Fatalf("counts lines: settle=%v authorize=%v", settleLines, authLines)
			}
			sf, af := fields(t, settleLines[0]), fields(t, authLines[0])
			if sf["passes"] != "11" || sf["added"] != `{"le_5ms":11}` {
				t.Fatalf("settle counts line: %s", settleLines[0])
			}
			if af["passes"] != "1" || af["added"] != `{"le_5ms":1}` {
				t.Fatalf("authorize counts line: %s", authLines[0])
			}
			if !slices.Equal(fieldOrder(t, settleLines[0]), fieldOrder(t, authLines[0])) {
				t.Fatalf("counts line fields differ: settle=%v authorize=%v",
					fieldOrder(t, settleLines[0]), fieldOrder(t, authLines[0]))
			}
			upstream, _ := url.Parse(h.upstream.URL)
			edgeHost, _ := url.Parse(h.server.URL)
			for _, secret := range []string{base.Row.AuthorizationID, base.Row.WorkspaceID, token, "/internal",
				upstream.Host, edgeHost.Host} {
				if strings.Contains(settleLines[0], secret) {
					t.Fatalf("settle counts line %q names %q", settleLines[0], secret)
				}
			}
		})
	})

	t.Run("settles nil still times passed settles", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, func(cfg *Config) { cfg.Settles = nil }, nil, nil)
			resp, _ := h.post(t, base.Body, nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("settle with Settles nil: %d", resp.StatusCode)
			}
			synctest.Wait()
			h.edge.FlushPasses()
			if got := h.edge.SettlePassCounts().Passes; got != 1 {
				t.Fatalf("settle passes = %d, want 1", got)
			}
			if got := h.edge.PassCounts().Passes; got != 0 {
				t.Fatalf("authorize passes = %d, want 0", got)
			}
			if lines := h.logs.with(settleCountsPrefix); len(lines) != 1 || fields(t, lines[0])["passes"] != "1" {
				t.Fatalf("settle counts lines: %v", lines)
			}
			if lines := h.logs.with(countsPrefix); len(lines) != 0 {
				t.Fatalf("unexpected authorize counts lines: %v", lines)
			}
		})
	})
}

func TestSettleAnsweredByEdgeIsNotTimed(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, func(p *routingsnapshot.EdgePolicy) {
			ws := []string{base.Row.WorkspaceID}
			p.FastpathEdgeSettles.AnswerWorkspaces = &ws
		}, nil)
		// Answered 200 by the edge itself.
		resp, body := h.post(t, base.Body, nil)
		if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
			t.Fatalf("edge answer: %d %q", resp.StatusCode, body)
		}
		if len(h.pyRequests()) != 0 {
			t.Fatalf("answered settle reached Python: %d", len(h.pyRequests()))
		}
		// Answered 400 by the edge when the body cannot be read in handleSettle.
		badReq := httptest.NewRequest(http.MethodPost, settlePath, failingReader{})
		badReq.Header.Set(TokenHeader, token)
		badReq.Header.Set(settlementModeHeader, "async-v1")
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, badReq)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("bad body in handleSettle: %d", rec.Code)
		}
		// Answered 400 by the edge on the signed fall-through path.
		badFallthrough := httptest.NewRequest(http.MethodPost, settlePath, failingReader{})
		badFallthrough.Header.Set(TokenHeader, token)
		badFallthrough.Header.Set(BootHeader, "kid=boot-1,sig=AA")
		rec2 := httptest.NewRecorder()
		h.edge.ServeHTTP(rec2, badFallthrough)
		if rec2.Code != http.StatusBadRequest {
			t.Fatalf("bad body on fall-through: %d", rec2.Code)
		}

		h.waitInflight()
		h.edge.FlushPasses()
		if c := h.edge.SettlePassCounts(); c.Passes != 0 {
			t.Fatalf("settle passes = %+v, want 0", c)
		}
		if c := h.edge.PassCounts(); c.Passes != 0 {
			t.Fatalf("authorize passes = %+v, want 0", c)
		}
		if lines := append(h.logs.with(settleCountsPrefix), h.logs.with(settleSlowPrefix)...); len(lines) != 0 {
			t.Fatalf("unexpected settle pass lines: %v", lines)
		}
	})
}

func TestSettleWithoutTokenIsNotTimed(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		// No internal token: passed as it is, untimed.
		resp, _ := h.post(t, base.Body, map[string]string{TokenHeader: ""})
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("no token settle: %d", resp.StatusCode)
		}
		// Wrong internal token: passed as it is, untimed.
		resp, _ = h.post(t, base.Body, map[string]string{TokenHeader: "wrong-token"})
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("wrong token settle: %d", resp.StatusCode)
		}
		// Wrong method on settle path with token: untimed.
		getReq, err := http.NewRequest(http.MethodGet, h.server.URL+settlePath, nil)
		if err != nil {
			t.Fatal(err)
		}
		getReq.Header.Set(TokenHeader, token)
		if res := h.doRequest(getReq); res.err != nil || res.resp.StatusCode != http.StatusOK {
			t.Fatalf("GET settle: %+v", res)
		}
		// Versioned settle path with token: untimed.
		v1Req, err := http.NewRequest(http.MethodPost, h.server.URL+"/v1"+settlePath, strings.NewReader(base.Body))
		if err != nil {
			t.Fatal(err)
		}
		v1Req.Header.Set(TokenHeader, token)
		if res := h.doRequest(v1Req); res.err != nil || res.resp.StatusCode != http.StatusOK {
			t.Fatalf("v1 settle: %+v", res)
		}
		// One valid settle with the token so any earlier timed request would already
		// have been observed.
		resp, _ = h.post(t, base.Body, nil)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("valid settle: %d", resp.StatusCode)
		}
		h.waitInflight()
		synctest.Wait()
		if c := h.edge.SettlePassCounts(); c.Passes != 1 {
			t.Fatalf("settle passes = %+v, want 1", c)
		}
		if c := h.edge.PassCounts(); c.Passes != 0 {
			t.Fatalf("authorize passes = %+v, want 0", c)
		}
	})
}

func TestSettleSlowLineAtOverOneSecondAndPhasesAddToTotal(t *testing.T) {
	t.Run("threshold is strictly over one second", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var pyDelay atomic.Int64
			h, logs := newTimedHarness(t, timedOpts{})
			h.respond = func(w http.ResponseWriter) {
				if d := time.Duration(pyDelay.Load()); d > 0 {
					time.Sleep(d)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}
			sendSettle := func(delay time.Duration) {
				pyDelay.Store(int64(delay))
				resp := h.send(t, http.MethodPost, settlePath, `{}`, map[string]string{TokenHeader: token})
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				synctest.Wait()
			}
			// 600 ms is over authorize's SlowPass (500 ms) but under SlowSettlePass (1 s).
			sendSettle(600 * time.Millisecond)
			if c := h.edge.SettlePassCounts(); c.Passes != 1 || c.Slow != 0 || len(logs.with(settleSlowPrefix)) != 0 {
				t.Fatalf("600ms settle logged slow: %+v %v", c, logs.with(settleSlowPrefix))
			}
			// Exactly 1 s is not over one second.
			sendSettle(time.Second)
			if c := h.edge.SettlePassCounts(); c.Passes != 2 || c.Slow != 0 || len(logs.with(settleSlowPrefix)) != 0 {
				t.Fatalf("1s settle logged slow: %+v %v", c, logs.with(settleSlowPrefix))
			}
			// 1001 ms is over one second and logs fastpath edge settle pass slow.
			sendSettle(time.Second + time.Millisecond)
			if c := h.edge.SettlePassCounts(); c.Passes != 3 || c.Slow != 1 {
				t.Fatalf("1001ms settle counts: %+v", c)
			}
			got := logs.with(settleSlowPrefix)
			if len(got) != 1 {
				t.Fatalf("settle slow lines = %d, want 1: %v", len(got), got)
			}
			f := fields(t, got[0])
			sum := ms(t, f, "edge_ms") + ms(t, f, "conn_ms") + ms(t, f, "write_ms") +
				ms(t, f, "python_ms") + ms(t, f, "response_ms")
			if totalMS := ms(t, f, "total_ms"); sum != totalMS || totalMS != 1001 || f["phase"] != PassPhasePython {
				t.Fatalf("settle slow line: sum=%d total=%d line=%s", sum, totalMS, got[0])
			}
			// Verify 1 s + 1 ns directly on the settle timer as well.
			directLogs := &logLines{}
			pt := newSettlePassTimer(directLogs.logf, time.Now, "0123456789abcdef", 0, time.Minute)
			t0 := time.Now()
			pt.observe(idlePass(t0), t0.Add(time.Second), false)
			pt.observe(idlePass(t0), t0.Add(time.Second+time.Nanosecond), false)
			pt.flush()
			if slowLines := directLogs.with(settleSlowPrefix); len(slowLines) != 1 {
				t.Fatalf("1s vs 1s+1ns slow lines: %v", slowLines)
			}
		})
	})

	t.Run("five phases add to total and added excludes python", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			base := settleVectorNamed(t, "chat_stream_minimal")
			h := newSettleHarness(t, base, func(cfg *Config) {
				orig := cfg.Clock()
				start := time.Now()
				cfg.Clock = func() time.Time { return orig.Add(time.Since(start)) }
			}, func(p *routingsnapshot.EdgePolicy) {
				ws := []string{base.Row.WorkspaceID}
				p.FastpathEdgeSettles.AnswerWorkspaces = &ws
			}, nil)
			// Hold ReadSettleRow for 12 ms so edge_ms is 12, then decline to answer so
			// handleSettle forwards to Python.
			origRow := h.rows.by[base.Row.AuthorizationID]
			h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
				time.Sleep(12 * time.Millisecond)
				return origRow, true, nil
			}
			h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{Status: frontdoor.Busy}, "busy"
			}
			// Add 20 ms to the dial so conn_ms is 20 and 40 ms before
			// WroteRequest so write_ms is 40 (pushing added from le_100ms to le_250ms).
			tr := h.edge.proxy.Transport.(tracedTransport)
			baseTr := tr.base.(*http.Transport)
			origDial := baseTr.DialContext
			baseTr.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
				time.Sleep(20 * time.Millisecond)
				return origDial(ctx, network, addr)
			}
			tr.base = delayedHeaderHandoff{RoundTripper: baseTr, wroteDelay: 40 * time.Millisecond}
			h.edge.proxy.Transport = tr
			// Synchronize WroteRequest and ModifyResponse so python_ms and response_ms
			// take exact fake durations without scheduling races.
			wroteDone := make(chan struct{})
			var wroteOnce sync.Once
			h.edge.proxy.Transport = afterTheEdge{RoundTripper: h.edge.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) {
					wroteOnce.Do(func() { close(wroteDone) })
				}}
			}}
			headersDone := make(chan struct{})
			var headersOnce sync.Once
			origModify := h.edge.proxy.ModifyResponse
			h.edge.proxy.ModifyResponse = func(resp *http.Response) error {
				if err := origModify(resp); err != nil {
					return err
				}
				headersOnce.Do(func() { close(headersDone) })
				return nil
			}
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				<-wroteDone
				time.Sleep(1050 * time.Millisecond)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", strconv.Itoa(len(base.Expect.Ask.Won)))
				w.WriteHeader(http.StatusOK)
				w.(http.Flusher).Flush()
				<-headersDone
				time.Sleep(30 * time.Millisecond)
				_, _ = w.Write([]byte(base.Expect.Ask.Won))
			})

			resp, _ := h.post(t, base.Body, nil)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d", resp.StatusCode)
			}
			h.waitInflight()
			synctest.Wait()

			// Also log one authorize slow line to verify identical field names.
			h.edge.passes.slow = -1
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			})
			authReq, err := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
			if err != nil {
				t.Fatal(err)
			}
			authReq.Header.Set(TokenHeader, token)
			if res := h.doRequest(authReq); res.err != nil {
				t.Fatal(res.err)
			}
			synctest.Wait()
			h.edge.FlushPasses()

			settleSlow := h.logs.with(settleSlowPrefix)
			authSlow := h.logs.with(slowPrefix)
			if len(settleSlow) != 1 || len(authSlow) != 1 {
				t.Fatalf("slow lines: settle=%v authorize=%v", settleSlow, authSlow)
			}
			if !slices.Equal(fieldOrder(t, settleSlow[0]), fieldOrder(t, authSlow[0])) {
				t.Fatalf("slow line fields differ: settle=%v authorize=%v",
					fieldOrder(t, settleSlow[0]), fieldOrder(t, authSlow[0]))
			}
			f := fields(t, settleSlow[0])
			edgeMS, connMS, writeMS, pyMS, respMS, totalMS := ms(t, f, "edge_ms"), ms(t, f, "conn_ms"),
				ms(t, f, "write_ms"), ms(t, f, "python_ms"), ms(t, f, "response_ms"), ms(t, f, "total_ms")
			if edgeMS != 12 || connMS != 20 || writeMS != 40 || pyMS != 1050 || respMS != 30 ||
				edgeMS+connMS+writeMS+pyMS+respMS != totalMS || totalMS != 1152 ||
				f["phase"] != PassPhasePython || f["connection"] != PassConnNew ||
				f["status"] != "200" || f["aborted"] != "false" {
				t.Fatalf("unexpected settle phases: %s", settleSlow[0])
			}
			// Added time is 1152 - 1050 = 102 ms (le_250ms), distinct from
			// total (gt_1s) and from leaving out write (62 ms, le_100ms).
			settleCounts := h.logs.with(settleCountsPrefix)
			if len(settleCounts) != 1 || fields(t, settleCounts[0])["added"] != `{"le_250ms":1}` {
				t.Fatalf("settle counts line: %v", settleCounts)
			}
		})
	})

	t.Run("slow log never holds a settle and aborted settle is counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			release := make(chan struct{})
			logs := &logLines{}
			blocked := func(format string, args ...any) {
				<-release
				logs.logf(format, args...)
			}
			h, _ := newTimedHarness(t, timedOpts{logf: blocked})
			defer close(release)
			h.edge.settlePasses.slow = -1
			h.edge.settlePasses.out = make(chan string, 1)
			returned := make(chan struct{}, 3)
			server, pl := newPipeServer(10004, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				h.edge.ServeHTTP(w, r)
				returned <- struct{}{}
			}))
			t.Cleanup(server.Close)
			h.server = server
			clientTr := &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: pl.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{
				Timeout:   time.Minute,
				Transport: clientTr,
			}
			atNoCost(t, "three settle passes with the log held", func() {
				for range 3 {
					req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, strings.NewReader(`{}`))
					if err != nil {
						t.Error(err)
						return
					}
					req.Header.Set(TokenHeader, token)
					resp, err := client.Do(req)
					if err != nil {
						t.Error(err)
						return
					}
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
				}
				for range 3 {
					<-returned
				}
			})
			if c := h.edge.SettlePassCounts(); c.Passes != 3 || c.Dropped < 1 {
				t.Fatalf("settle counts with blocked log: %+v", c)
			}
		})

		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{})
			h.edge.settlePasses.slow = -1
			h.respond = func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}
			resp := h.send(t, http.MethodPost, settlePath, `{}`, map[string]string{TokenHeader: token})
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			synctest.Wait()
			if c := h.edge.SettlePassCounts(); c.Passes != 1 || c.Aborted != 1 {
				t.Fatalf("aborted settle counts: %+v", c)
			}
			got := logs.with(settleSlowPrefix)
			if len(got) != 1 || fields(t, got[0])["aborted"] != "true" {
				t.Fatalf("aborted settle slow line: %v", got)
			}
		})
	})
}

func TestHeartbeatPassedIsCountedApartFromAuthorizeAndSettle(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	t.Run("every heartbeat pass path counts in heartbeat timer only", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{atOnce: 1})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			expectPasses := func(step string, want int64) {
				t.Helper()
				synctest.Wait()
				if got := h.edge.HeartbeatPassCounts().Passes; got != want {
					t.Fatalf("%s: heartbeat passes = %d, want %d", step, got, want)
				}
				if got := h.edge.PassCounts().Passes; got != 0 {
					t.Fatalf("%s: authorize passes = %d, want 0", step, got)
				}
				if got := h.edge.SettlePassCounts().Passes; got != 0 {
					t.Fatalf("%s: settle passes = %d, want 0", step, got)
				}
			}

			// 1. Streamed body via settleBodyTap, signed with boot header.
			if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
				t.Fatalf("signed streamed heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("streamed signed", 1)

			// 2. Streamed body via settleBodyTap, without boot header.
			if rec := h.send(heartbeatPath, vec.RequestBody, nil); rec.Code != http.StatusOK {
				t.Fatalf("unsigned streamed heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("streamed unsigned", 2)

			// 3. Empty body path in handleHeartbeat.
			if rec := h.send(heartbeatPath, "", nil); rec.Code != http.StatusOK {
				t.Fatalf("empty heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("empty body", 3)

			// 4. Non-JSON Content-Type path in handleHeartbeat.
			nonJSON := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader("plain"))
			nonJSON.Header.Set(TokenHeader, hbTestToken)
			nonJSON.Header.Set("Content-Type", "text/plain")
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, nonJSON)
			if rec.Code != http.StatusOK {
				t.Fatalf("non-JSON heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("non-JSON content type", 4)

			// 5. Declared Content-Length over maxBody path in handleHeartbeat.
			if rec := h.send(heartbeatPath, strings.Repeat("x", maxBody+1), nil); rec.Code != http.StatusOK {
				t.Fatalf("oversized Content-Length heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("oversized Content-Length", 5)

			// 6. Busy path (slot == nil): hold the single comparison slot.
			sl := h.edge.heartbeats.acquireSlot()
			if sl == nil {
				t.Fatal("failed to hold heartbeat comparison slot")
			}
			if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
				sl.release()
				t.Fatalf("busy heartbeat: %d", rec.Code)
			}
			sl.release()
			h.waitInflight()
			expectPasses("busy slot", 6)

			// 7. Fall-through: no heartbeat rules in policy, unsigned.
			savedPol := h.edge.policy.policy()
			noRules := *savedPol.policy
			noRules.FastpathEdgeHeartbeats = nil
			h.edge.policy.current.Store(&heldPolicy{policy: &noRules, claims: savedPol.claims})
			if rec := h.send(heartbeatPath, vec.RequestBody, nil); rec.Code != http.StatusOK {
				t.Fatalf("no-rules unsigned heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("no-rules fall-through unsigned", 7)

			// 8. Fall-through: no heartbeat rules in policy, boot-signed.
			if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
				t.Fatalf("no-rules signed heartbeat: %d", rec.Code)
			}
			h.waitInflight()
			expectPasses("no-rules fall-through signed", 8)

			// 9. Fall-through: expired policy.
			staleClaims := savedPol.claims
			staleClaims.NotAfter = h.clock().Unix() - 1
			h.edge.policy.current.Store(&heldPolicy{policy: savedPol.policy, claims: staleClaims})
			if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
				t.Fatalf("expired-policy heartbeat: %d", rec.Code)
			}
			h.edge.policy.current.Store(savedPol)
			h.waitInflight()
			expectPasses("expired-policy fall-through", 9)

			// Send one settle and one authorize: neither may count in the heartbeat
			// timer, and each counts in its own timer.
			if rec := h.send(settlePath, `{}`, nil); rec.Code != http.StatusOK {
				t.Fatalf("settle: %d", rec.Code)
			}
			if rec := h.send(authorizePath, authorizeBody, nil); rec.Code != http.StatusOK {
				t.Fatalf("authorize: %d", rec.Code)
			}
			synctest.Wait()
			h.edge.FlushPasses()

			if got := h.edge.HeartbeatPassCounts().Passes; got != 9 {
				t.Fatalf("heartbeat passes after settle and authorize = %d, want 9", got)
			}
			if got := h.edge.SettlePassCounts().Passes; got != 1 {
				t.Fatalf("settle passes = %d, want 1", got)
			}
			if got := h.edge.PassCounts().Passes; got != 1 {
				t.Fatalf("authorize passes = %d, want 1", got)
			}
			hbLines := h.logs.with(heartbeatCountsPrefix)
			settleLines := h.logs.with(settleCountsPrefix)
			authLines := h.logs.with(countsPrefix)
			if len(hbLines) != 1 || len(settleLines) != 1 || len(authLines) != 1 {
				t.Fatalf("counts lines: heartbeat=%v settle=%v authorize=%v", hbLines, settleLines, authLines)
			}
			hf, sf, af := fields(t, hbLines[0]), fields(t, settleLines[0]), fields(t, authLines[0])
			if hf["passes"] != "9" || hf["added"] != `{"le_5ms":9}` {
				t.Fatalf("heartbeat counts line: %s", hbLines[0])
			}
			if sf["passes"] != "1" || sf["added"] != `{"le_5ms":1}` {
				t.Fatalf("settle counts line: %s", settleLines[0])
			}
			if af["passes"] != "1" || af["added"] != `{"le_5ms":1}` {
				t.Fatalf("authorize counts line: %s", authLines[0])
			}
			if !slices.Equal(fieldOrder(t, hbLines[0]), fieldOrder(t, authLines[0])) {
				t.Fatalf("counts line fields differ: heartbeat=%v authorize=%v",
					fieldOrder(t, hbLines[0]), fieldOrder(t, authLines[0]))
			}
			for _, secret := range []string{row.AuthorizationID, row.WorkspaceID, hbTestToken, "/internal",
				"upstream.internal", "edge.internal"} {
				if strings.Contains(hbLines[0], secret) {
					t.Fatalf("heartbeat counts line %q names %q", hbLines[0], secret)
				}
			}
		})
	})

	t.Run("heartbeats nil still times passed heartbeats", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{nilHeartbeats: true})
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			if rec := h.send(heartbeatPath, vec.RequestBody, nil); rec.Code != http.StatusOK {
				t.Fatalf("unsigned heartbeat with Heartbeats nil: %d", rec.Code)
			}
			if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
				t.Fatalf("signed heartbeat with Heartbeats nil: %d", rec.Code)
			}
			synctest.Wait()
			h.edge.FlushPasses()
			if got := h.edge.HeartbeatPassCounts().Passes; got != 2 {
				t.Fatalf("heartbeat passes = %d, want 2", got)
			}
			if got := h.edge.PassCounts().Passes; got != 0 {
				t.Fatalf("authorize passes = %d, want 0", got)
			}
			if got := h.edge.SettlePassCounts().Passes; got != 0 {
				t.Fatalf("settle passes = %d, want 0", got)
			}
			if lines := h.logs.with(heartbeatCountsPrefix); len(lines) != 1 || fields(t, lines[0])["passes"] != "2" {
				t.Fatalf("heartbeat counts lines: %v", lines)
			}
			if lines := h.logs.with(countsPrefix); len(lines) != 0 {
				t.Fatalf("unexpected authorize counts lines: %v", lines)
			}
			if lines := h.logs.with(settleCountsPrefix); len(lines) != 0 {
				t.Fatalf("unexpected settle counts lines: %v", lines)
			}
		})
	})
}

func TestHeartbeatAnsweredByEdgeIsNotTimed(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{noRules: true})

		// Answered 400 by the edge when Host is absent.
		noHost := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
		noHost.Host = ""
		noHost.Header.Set(TokenHeader, hbTestToken)
		noHost.Header.Set("Content-Type", "application/json")
		rec1 := httptest.NewRecorder()
		h.edge.ServeHTTP(rec1, noHost)
		if rec1.Code != http.StatusBadRequest {
			t.Fatalf("missing Host heartbeat: %d", rec1.Code)
		}

		// Answered 400 by the edge on the signed fall-through path when the body
		// cannot be read.
		badFallthrough := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, failingReader{})
		badFallthrough.Header.Set(TokenHeader, hbTestToken)
		badFallthrough.Header.Set("Content-Type", "application/json")
		badFallthrough.Header.Set(BootHeader, "kid=boot-made-up,sig=AA")
		rec2 := httptest.NewRecorder()
		h.edge.ServeHTTP(rec2, badFallthrough)
		if rec2.Code != http.StatusBadRequest {
			t.Fatalf("bad body on no-rules fall-through: %d", rec2.Code)
		}

		// Answered 400 by the edge with Heartbeats nil and an unreadable body.
		hNil := newHeartbeatHarness(t, hbOpts{nilHeartbeats: true})
		badNil := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, failingReader{})
		badNil.Header.Set(TokenHeader, hbTestToken)
		badNil.Header.Set("Content-Type", "application/json")
		badNil.Header.Set(BootHeader, "kid=boot-made-up,sig=AA")
		rec3 := httptest.NewRecorder()
		hNil.edge.ServeHTTP(rec3, badNil)
		if rec3.Code != http.StatusBadRequest {
			t.Fatalf("bad body with Heartbeats nil: %d", rec3.Code)
		}

		h.waitInflight()
		h.edge.FlushPasses()
		hNil.edge.FlushPasses()

		for name, hh := range map[string]*hbHarness{"no_rules": h, "nil_heartbeats": hNil} {
			hh.upMu.Lock()
			saw := len(hh.upSaw)
			hh.upMu.Unlock()
			if saw != 0 {
				t.Fatalf("%s: answered heartbeat reached Python: %d", name, saw)
			}
			if c := hh.edge.HeartbeatPassCounts(); c.Passes != 0 {
				t.Fatalf("%s: heartbeat passes = %+v, want 0", name, c)
			}
			if c := hh.edge.SettlePassCounts(); c.Passes != 0 {
				t.Fatalf("%s: settle passes = %+v, want 0", name, c)
			}
			if c := hh.edge.PassCounts(); c.Passes != 0 {
				t.Fatalf("%s: authorize passes = %+v, want 0", name, c)
			}
			if lines := append(hh.logs.with(heartbeatCountsPrefix), hh.logs.with(heartbeatSlowPrefix)...); len(lines) != 0 {
				t.Fatalf("%s: unexpected heartbeat pass lines: %v", name, lines)
			}
		}
	})
}

func TestHeartbeatWithoutTokenIsNotTimed(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{})
		h.rows.by[row.AuthorizationID] = row
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(pyBody))
		})

		// No internal token: passed as it is, untimed.
		noTok := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
		noTok.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, noTok)
		if rec.Code != http.StatusOK {
			t.Fatalf("no token heartbeat: %d", rec.Code)
		}

		// Wrong internal token: passed as it is, untimed.
		wrongTok := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
		wrongTok.Header.Set(TokenHeader, "wrong-token")
		wrongTok.Header.Set("Content-Type", "application/json")
		rec = httptest.NewRecorder()
		h.edge.ServeHTTP(rec, wrongTok)
		if rec.Code != http.StatusOK {
			t.Fatalf("wrong token heartbeat: %d", rec.Code)
		}

		// Wrong method on heartbeat path with token: untimed.
		getReq := httptest.NewRequest(http.MethodGet, "http://edge.internal"+heartbeatPath, nil)
		getReq.Header.Set(TokenHeader, hbTestToken)
		rec = httptest.NewRecorder()
		h.edge.ServeHTTP(rec, getReq)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET heartbeat: %d", rec.Code)
		}

		// Versioned heartbeat path with token: untimed.
		if rec := h.send("/v1"+heartbeatPath, vec.RequestBody, nil); rec.Code != http.StatusOK {
			t.Fatalf("v1 heartbeat: %d", rec.Code)
		}

		// One valid heartbeat with the token so any earlier timed request would
		// already have been observed.
		if rec := h.sendSigned(vec.RequestBody); rec.Code != http.StatusOK {
			t.Fatalf("valid heartbeat: %d", rec.Code)
		}
		h.waitInflight()
		synctest.Wait()
		if c := h.edge.HeartbeatPassCounts(); c.Passes != 1 {
			t.Fatalf("heartbeat passes = %+v, want 1", c)
		}
		if c := h.edge.SettlePassCounts(); c.Passes != 0 {
			t.Fatalf("settle passes = %+v, want 0", c)
		}
		if c := h.edge.PassCounts(); c.Passes != 0 {
			t.Fatalf("authorize passes = %+v, want 0", c)
		}
	})
}

func TestHeartbeatSlowLineAtOverOneSecondAndPhasesAddToTotal(t *testing.T) {
	t.Run("threshold is strictly over one second", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var pyDelay atomic.Int64
			h, logs := newTimedHarness(t, timedOpts{})
			h.respond = func(w http.ResponseWriter) {
				if d := time.Duration(pyDelay.Load()); d > 0 {
					time.Sleep(d)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"accepted":true}`))
			}
			sendHB := func(delay time.Duration) {
				pyDelay.Store(int64(delay))
				resp := h.send(t, http.MethodPost, heartbeatPath, `{}`, map[string]string{TokenHeader: token})
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				synctest.Wait()
			}
			// 600 ms is over authorize's SlowPass (500 ms) but under SlowHeartbeatPass (1 s).
			sendHB(600 * time.Millisecond)
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 1 || c.Slow != 0 || len(logs.with(heartbeatSlowPrefix)) != 0 {
				t.Fatalf("600ms heartbeat logged slow: %+v %v", c, logs.with(heartbeatSlowPrefix))
			}
			// Exactly 1 s is not over one second.
			sendHB(time.Second)
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 2 || c.Slow != 0 || len(logs.with(heartbeatSlowPrefix)) != 0 {
				t.Fatalf("1s heartbeat logged slow: %+v %v", c, logs.with(heartbeatSlowPrefix))
			}
			// 1001 ms is over one second and logs fastpath edge heartbeat pass slow.
			sendHB(time.Second + time.Millisecond)
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 3 || c.Slow != 1 {
				t.Fatalf("1001ms heartbeat counts: %+v", c)
			}
			if h.edge.PassCounts().Passes != 0 || h.edge.SettlePassCounts().Passes != 0 {
				t.Fatalf("other timers counted heartbeat: auth=%+v settle=%+v",
					h.edge.PassCounts(), h.edge.SettlePassCounts())
			}
			got := logs.with(heartbeatSlowPrefix)
			if len(got) != 1 {
				t.Fatalf("heartbeat slow lines = %d, want 1: %v", len(got), got)
			}
			f := fields(t, got[0])
			sum := ms(t, f, "edge_ms") + ms(t, f, "conn_ms") + ms(t, f, "write_ms") +
				ms(t, f, "python_ms") + ms(t, f, "response_ms")
			if totalMS := ms(t, f, "total_ms"); sum != totalMS || totalMS != 1001 || f["phase"] != PassPhasePython {
				t.Fatalf("heartbeat slow line: sum=%d total=%d line=%s", sum, totalMS, got[0])
			}
			// Verify 1 s + 1 ns directly on the heartbeat timer as well.
			directLogs := &logLines{}
			pt := newHeartbeatPassTimer(directLogs.logf, time.Now, "0123456789abcdef", 0, time.Minute)
			t0 := time.Now()
			pt.observe(idlePass(t0), t0.Add(time.Second), false)
			pt.observe(idlePass(t0), t0.Add(time.Second+time.Nanosecond), false)
			pt.flush()
			if slowLines := directLogs.with(heartbeatSlowPrefix); len(slowLines) != 1 {
				t.Fatalf("1s vs 1s+1ns slow lines: %v", slowLines)
			}
		})
	})

	t.Run("five phases add to total and added excludes python", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
			row := vec.Row.toSettleRow(t)
			pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

			var pyHandler atomic.Pointer[func(http.ResponseWriter, *http.Request)]
			upstream, upPipe := newPipeServer(10111, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				(*pyHandler.Load())(w, r)
			}))
			t.Cleanup(upstream.Close)
			baseTr := &http.Transport{
				DisableCompression:  true,
				MaxIdleConnsPerHost: 16,
				DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
					time.Sleep(20 * time.Millisecond)
					return upPipe.dial(ctx, network, addr)
				},
			}
			t.Cleanup(baseTr.CloseIdleConnections)

			h := newHeartbeatHarness(t, hbOpts{transport: baseTr})
			origClock := h.clock()
			bubbleStart := time.Now()
			advancingClock := func() time.Time { return origClock.Add(time.Since(bubbleStart)) }
			h.edge.heartbeatPasses.clock = advancingClock
			h.edge.passes.clock = advancingClock
			tr := h.edge.proxy.Transport.(tracedTransport)
			tr.base = delayedHeaderHandoff{RoundTripper: tr.base, wroteDelay: 40 * time.Millisecond}
			h.edge.proxy.Transport = tr
			h.rows.by[row.AuthorizationID] = row
			edgeSrv, edgePipe := newPipeServer(10112, false, nil, h.edge)
			t.Cleanup(edgeSrv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			// Synchronize WroteRequest and ModifyResponse per call so python_ms and
			// response_ms take exact fake durations without scheduling races.
			var gateMu sync.Mutex
			var wroteDone, headersDone chan struct{}
			var wroteOnce, headersOnce *sync.Once
			resetGates := func() {
				gateMu.Lock()
				wroteDone = make(chan struct{})
				headersDone = make(chan struct{})
				wroteOnce = &sync.Once{}
				headersOnce = &sync.Once{}
				gateMu.Unlock()
			}
			h.edge.proxy.Transport = afterTheEdge{RoundTripper: h.edge.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) {
					gateMu.Lock()
					o, ch := wroteOnce, wroteDone
					gateMu.Unlock()
					if o != nil {
						o.Do(func() { close(ch) })
					}
				}}
			}}
			origModify := h.edge.proxy.ModifyResponse
			h.edge.proxy.ModifyResponse = func(resp *http.Response) error {
				if err := origModify(resp); err != nil {
					return err
				}
				gateMu.Lock()
				o, ch := headersOnce, headersDone
				gateMu.Unlock()
				if o != nil {
					o.Do(func() { close(ch) })
				}
				return nil
			}
			setPy := func(fn func(http.ResponseWriter, *http.Request)) { pyHandler.Store(&fn) }

			// 1. Fall-through with boot verification delayed 12 ms so edge_ms is 12,
			// new dial takes 20 ms so conn_ms is 20, python takes 1050 ms and
			// response takes 30 ms.
			savedPol := h.edge.policy.policy()
			noRules := *savedPol.policy
			noRules.FastpathEdgeHeartbeats = nil
			h.edge.policy.current.Store(&heldPolicy{policy: &noRules, claims: savedPol.claims})
			origBoot := h.boots.by[h.bootKid]
			h.boots.hook = func(context.Context, string) (Boot, bool, error) {
				time.Sleep(12 * time.Millisecond)
				return origBoot, true, nil
			}
			resetGates()
			setPy(func(w http.ResponseWriter, _ *http.Request) {
				<-wroteDone
				time.Sleep(1050 * time.Millisecond)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", strconv.Itoa(len(pyBody)))
				w.WriteHeader(http.StatusOK)
				w.(http.Flusher).Flush()
				<-headersDone
				time.Sleep(30 * time.Millisecond)
				_, _ = w.Write([]byte(pyBody))
			})
			req1, err := http.NewRequest(http.MethodPost, edgeSrv.URL+heartbeatPath, strings.NewReader(vec.RequestBody))
			if err != nil {
				t.Fatal(err)
			}
			req1.Header.Set(TokenHeader, hbTestToken)
			req1.Header.Set("Content-Type", "application/json")
			req1.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			resp1, err := client.Do(req1)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(resp1.Body)
			_ = resp1.Body.Close()
			if resp1.StatusCode != http.StatusOK {
				t.Fatalf("fall-through heartbeat status = %d", resp1.StatusCode)
			}
			h.waitInflight()
			synctest.Wait()

			// 2. Heartbeat passed by handleHeartbeat itself on the now-idle
			// connection: edge_ms=0, conn_ms=0, python_ms=1050, response_ms=20.
			h.boots.hook = nil
			h.edge.policy.current.Store(savedPol)
			resetGates()
			setPy(func(w http.ResponseWriter, _ *http.Request) {
				<-wroteDone
				time.Sleep(1050 * time.Millisecond)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", strconv.Itoa(len(pyBody)))
				w.WriteHeader(http.StatusOK)
				w.(http.Flusher).Flush()
				<-headersDone
				time.Sleep(20 * time.Millisecond)
				_, _ = w.Write([]byte(pyBody))
			})
			req2, err := http.NewRequest(http.MethodPost, edgeSrv.URL+heartbeatPath, strings.NewReader(vec.RequestBody))
			if err != nil {
				t.Fatal(err)
			}
			req2.Header.Set(TokenHeader, hbTestToken)
			req2.Header.Set("Content-Type", "application/json")
			req2.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			resp2, err := client.Do(req2)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(resp2.Body)
			_ = resp2.Body.Close()
			if resp2.StatusCode != http.StatusOK {
				t.Fatalf("handleHeartbeat status = %d", resp2.StatusCode)
			}
			h.waitInflight()
			synctest.Wait()

			// Also log one authorize slow line to verify identical field names.
			h.edge.passes.slow = -1
			gateMu.Lock()
			wroteOnce, headersOnce = nil, nil
			gateMu.Unlock()
			setPy(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			})
			authReq, err := http.NewRequest(http.MethodPost, edgeSrv.URL+authorizePath, strings.NewReader(authorizeBody))
			if err != nil {
				t.Fatal(err)
			}
			authReq.Header.Set(TokenHeader, hbTestToken)
			authResp, err := client.Do(authReq)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(authResp.Body)
			_ = authResp.Body.Close()
			synctest.Wait()
			h.edge.FlushPasses()

			hbSlow := h.logs.with(heartbeatSlowPrefix)
			authSlow := h.logs.with(slowPrefix)
			if len(hbSlow) != 2 || len(authSlow) != 1 {
				t.Fatalf("slow lines: heartbeat=%v authorize=%v", hbSlow, authSlow)
			}
			if !slices.Equal(fieldOrder(t, hbSlow[0]), fieldOrder(t, authSlow[0])) {
				t.Fatalf("slow line fields differ: heartbeat=%v authorize=%v",
					fieldOrder(t, hbSlow[0]), fieldOrder(t, authSlow[0]))
			}
			f0 := fields(t, hbSlow[0])
			if edgeMS, connMS, writeMS, pyMS, respMS, totalMS := ms(t, f0, "edge_ms"), ms(t, f0, "conn_ms"),
				ms(t, f0, "write_ms"), ms(t, f0, "python_ms"), ms(t, f0, "response_ms"), ms(t, f0, "total_ms"); edgeMS != 12 ||
				connMS != 20 || writeMS != 40 || pyMS != 1050 || respMS != 30 ||
				edgeMS+connMS+writeMS+pyMS+respMS != totalMS || totalMS != 1152 ||
				f0["phase"] != PassPhasePython || f0["connection"] != PassConnNew ||
				f0["status"] != "200" || f0["aborted"] != "false" {
				t.Fatalf("unexpected fall-through heartbeat phases: %s", hbSlow[0])
			}
			f1 := fields(t, hbSlow[1])
			if edgeMS, connMS, writeMS, pyMS, respMS, totalMS := ms(t, f1, "edge_ms"), ms(t, f1, "conn_ms"),
				ms(t, f1, "write_ms"), ms(t, f1, "python_ms"), ms(t, f1, "response_ms"), ms(t, f1, "total_ms"); edgeMS != 0 ||
				connMS != 0 || writeMS != 40 || pyMS != 1050 || respMS != 20 ||
				edgeMS+connMS+writeMS+pyMS+respMS != totalMS || totalMS != 1110 ||
				f1["phase"] != PassPhasePython || f1["connection"] != PassConnIdle ||
				f1["status"] != "200" || f1["aborted"] != "false" {
				t.Fatalf("unexpected handleHeartbeat phases: %s", hbSlow[1])
			}
			// Added times are 1152 - 1050 = 102 ms (le_250ms) and 1110 - 1050 = 60 ms
			// (le_100ms), distinct from total (gt_1s) and from leaving out write.
			wantCounts := heartbeatCountsPrefix +
				`seconds=1 passes=2 aborted=0 connection={"idle":1,"new":1} conn_wait={"le_100ms":1} ` +
				`slow=2 slow_by_phase={"python":2} unlogged=0 dropped=0 added={"le_100ms":1,"le_250ms":1}`
			hbCounts := h.logs.with(heartbeatCountsPrefix)
			if len(hbCounts) != 1 || hbCounts[0] != wantCounts {
				t.Fatalf("heartbeat counts line:\n got: %v\nwant: %s", hbCounts, wantCounts)
			}
		})
	})

	t.Run("slow log never holds a heartbeat and aborted heartbeat is counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			release := make(chan struct{})
			logs := &logLines{}
			blocked := func(format string, args ...any) {
				<-release
				logs.logf(format, args...)
			}
			h, _ := newTimedHarness(t, timedOpts{logf: blocked})
			defer close(release)
			h.edge.heartbeatPasses.slow = -1
			h.edge.heartbeatPasses.out = make(chan string, 1)
			returned := make(chan struct{}, 3)
			server, pl := newPipeServer(10114, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				h.edge.ServeHTTP(w, r)
				returned <- struct{}{}
			}))
			t.Cleanup(server.Close)
			h.server = server
			clientTr := &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: pl.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{
				Timeout:   time.Minute,
				Transport: clientTr,
			}
			atNoCost(t, "three heartbeat passes with the log held", func() {
				for range 3 {
					req, err := http.NewRequest(http.MethodPost, h.server.URL+heartbeatPath, strings.NewReader(`{}`))
					if err != nil {
						t.Error(err)
						return
					}
					req.Header.Set(TokenHeader, token)
					resp, err := client.Do(req)
					if err != nil {
						t.Error(err)
						return
					}
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
				}
				for range 3 {
					<-returned
				}
			})
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 3 || c.Dropped < 1 {
				t.Fatalf("heartbeat counts with blocked log: %+v", c)
			}
		})

		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{})
			h.edge.heartbeatPasses.slow = -1
			h.respond = func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"accepted":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}
			resp := h.send(t, http.MethodPost, heartbeatPath, `{}`, map[string]string{TokenHeader: token})
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			synctest.Wait()
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 1 || c.Aborted != 1 {
				t.Fatalf("aborted heartbeat counts: %+v", c)
			}
			got := logs.with(heartbeatSlowPrefix)
			if len(got) != 1 || fields(t, got[0])["aborted"] != "true" {
				t.Fatalf("aborted heartbeat slow line: %v", got)
			}
		})
	})
}

func TestDefaultTransportDoesNotSpeakHTTP2(t *testing.T) {
	// Verify that New's default transport keeps HTTP/2 off under Go 1.26's
	// Transport.protocols rules and does not offer "h2" in a TLS ClientHello.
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

	upstream, err := url.Parse(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	e, err := New(Config{Token: token, Upstream: upstream, Boots: &boots{}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(e.FlushPasses)

	tr, ok := e.cfg.Transport.(*http.Transport)
	if !ok {
		t.Fatalf("default transport is %T, want *http.Transport", e.cfg.Transport)
	}
	defer tr.CloseIdleConnections()

	// Check the config fields as Go 1.26's Transport.protocols() reads them.
	if tr.Protocols != nil {
		if tr.Protocols.HTTP2() || tr.Protocols.UnencryptedHTTP2() {
			t.Fatalf("default transport Protocols enables HTTP/2: %+v", tr.Protocols)
		}
	} else if tr.TLSNextProto != nil {
		if tr.TLSNextProto["h2"] != nil {
			t.Fatalf("default transport TLSNextProto enables h2")
		}
	} else {
		hasCustomDialer := tr.Dial != nil || tr.DialContext != nil || tr.DialTLS != nil || tr.DialTLSContext != nil
		if tr.ForceAttemptHTTP2 || (!hasCustomDialer && tr.TLSClientConfig == nil) {
			t.Fatalf("default transport leaves HTTP/2 enabled: ForceAttemptHTTP2=%t customDialer=%t tlsConfig=%v",
				tr.ForceAttemptHTTP2, hasCustomDialer, tr.TLSClientConfig != nil)
		}
	}

	// Trigger Transport's own protocol initialization on the unmodified default
	// transport and inspect the ALPN list sent in ClientHello.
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
			t.Fatalf("default transport offered h2 in TLS ALPN: %v", offered)
		}
	default:
		t.Fatalf("TLS server saw no ClientHello (RoundTrip err=%v)", err)
	}
	if tr.TLSNextProto["h2"] != nil {
		t.Fatalf("default transport registered h2 in TLSNextProto after RoundTrip")
	}
}

func TestProxyRefusalBeforeRoundTripIsNotCounted(t *testing.T) {
	t.Run("local proxy 502 before RoundTrip is not counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{})
			h.edge.passes.slow = -1
			h.edge.settlePasses.slow = -1
			h.edge.heartbeatPasses.slow = -1

			var entered atomic.Int32
			tr := h.edge.proxy.Transport.(tracedTransport)
			origBase := tr.base
			tr.base = roundTripFunc(func(r *http.Request) (*http.Response, error) {
				entered.Add(1)
				return origBase.RoundTrip(r)
			})
			h.edge.proxy.Transport = tr

			// Connection: Upgrade with a non-printable Upgrade value makes
			// ReverseProxy return 502 before entering Transport.RoundTrip.
			badHeaders := map[string]string{
				TokenHeader:  token,
				"Connection": "Upgrade",
				"Upgrade":    "h2c\tbad",
			}
			for _, tc := range []struct {
				path string
				body string
			}{
				{settlePath, `{}`},
				{authorizePath, authorizeBody},
				{heartbeatPath, `{}`},
			} {
				resp := h.send(t, http.MethodPost, tc.path, tc.body, badHeaders)
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusBadGateway {
					t.Fatalf("%s status = %d, want 502", tc.path, resp.StatusCode)
				}
				if resp.Close || strings.EqualFold(resp.Header.Get("Connection"), "close") {
					t.Fatalf("%s dial failure set Connection: close (close=%v headers=%v)",
						tc.path, resp.Close, resp.Header)
				}
				if resp.Close || strings.EqualFold(resp.Header.Get("Connection"), "close") {
					t.Fatalf("%s local proxy refusal set Connection: close (close=%v headers=%v)",
						tc.path, resp.Close, resp.Header)
				}
			}
			synctest.Wait()
			h.edge.FlushPasses()

			if entered.Load() != 0 {
				t.Fatalf("RoundTrip entered %d times, want 0", entered.Load())
			}
			if c := h.edge.PassCounts(); c.Passes != 0 {
				t.Fatalf("authorize passes = %+v, want 0", c)
			}
			if c := h.edge.SettlePassCounts(); c.Passes != 0 {
				t.Fatalf("settle passes = %+v, want 0", c)
			}
			if c := h.edge.HeartbeatPassCounts(); c.Passes != 0 {
				t.Fatalf("heartbeat passes = %+v, want 0", c)
			}
			for _, prefix := range []string{slowPrefix, countsPrefix, settleSlowPrefix, settleCountsPrefix,
				heartbeatSlowPrefix, heartbeatCountsPrefix} {
				if lines := logs.with(prefix); len(lines) != 0 {
					t.Fatalf("unexpected %q lines: %v", prefix, lines)
				}
			}
		})
	})

	t.Run("settle with Settles enabled refused before RoundTrip is not counted", func(t *testing.T) {
		base := settleVectorNamed(t, "chat_stream_minimal")
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			resp, _ := h.post(t, base.Body, map[string]string{
				"Connection": "Upgrade",
				"Upgrade":    "h2c\tbad",
			})
			if resp.StatusCode != http.StatusBadGateway {
				t.Fatalf("status = %d, want 502", resp.StatusCode)
			}
			if resp.Close || strings.EqualFold(resp.Header.Get("Connection"), "close") {
				t.Fatalf("settle local proxy refusal set Connection: close (close=%v headers=%v)",
					resp.Close, resp.Header)
			}
			h.waitInflight()
			synctest.Wait()
			h.edge.FlushPasses()
			if c := h.edge.SettlePassCounts(); c.Passes != 0 {
				t.Fatalf("settle passes = %+v, want 0", c)
			}
		})
	})

	t.Run("dial failure enters RoundTrip and is still counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{closed: true, dialDelay: 150 * time.Millisecond})
			h.edge.passes.slow = -1
			h.edge.settlePasses.slow = -1
			h.edge.heartbeatPasses.slow = -1

			for _, tc := range []struct {
				path string
				body string
			}{
				{authorizePath, authorizeBody},
				{settlePath, `{}`},
				{heartbeatPath, `{}`},
			} {
				resp := h.send(t, http.MethodPost, tc.path, tc.body, map[string]string{TokenHeader: token})
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusBadGateway {
					t.Fatalf("%s status = %d, want 502", tc.path, resp.StatusCode)
				}
				if resp.Close || strings.EqualFold(resp.Header.Get("Connection"), "close") {
					t.Fatalf("%s dial failure set Connection: close (close=%v headers=%v)",
						tc.path, resp.Close, resp.Header)
				}
			}
			synctest.Wait()
			h.edge.FlushPasses()

			for _, tc := range []struct {
				name   string
				counts PassCounts
				slow   string
			}{
				{"authorize", h.edge.PassCounts(), slowPrefix},
				{"settle", h.edge.SettlePassCounts(), settleSlowPrefix},
				{"heartbeat", h.edge.HeartbeatPassCounts(), heartbeatSlowPrefix},
			} {
				if tc.counts.Passes != 1 || tc.counts.Connection[PassConnNone] != 1 ||
					tc.counts.Added["le_250ms"] != 1 {
					t.Fatalf("%s dial failure counts: %+v", tc.name, tc.counts)
				}
				slowLines := logs.with(tc.slow)
				if len(slowLines) != 1 {
					t.Fatalf("%s slow lines: %v", tc.name, slowLines)
				}
				f := fields(t, slowLines[0])
				if f["status"] != "unreached" || f["connection"] != PassConnNone || ms(t, f, "connect_errors") < 1 {
					t.Fatalf("%s slow line: %v", tc.name, f)
				}
			}
		})
	})
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestFullQueueMergesCountsIntoNextPeriod(t *testing.T) {
	makePass := func(start time.Time, edge, conn, write, python, resp time.Duration) (*passTrace, time.Time) {
		t1 := start.Add(edge)
		t2 := t1.Add(conn)
		t3 := t2.Add(write)
		t4 := t3.Add(python)
		return &passTrace{
			arrived:   start,
			forwarded: t1,
			gotConn:   t2,
			wrote:     t3,
			headers:   t4,
			reused:    true,
			wasIdle:   true,
		}, t4.Add(resp)
	}

	t.Run("unqueueable counts merge into next period while slow drops stay counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedWrite := make(chan struct{})
			var startOnce sync.Once
			release := make(chan struct{})
			var releaseOnce sync.Once
			unblock := func() { releaseOnce.Do(func() { close(release) }) }
			defer unblock()

			logs := &logLines{}
			blocked := func(format string, args ...any) {
				startOnce.Do(func() { close(startedWrite) })
				<-release
				logs.logf(format, args...)
			}
			pt := newPassTimer(blocked, time.Now, "0123456789abcdef", 0, time.Minute)
			pt.out = make(chan string, 1)
			pt.slow = 500 * time.Millisecond
			t.Cleanup(pt.flush)

			// Period 1: pass 1 blocks in the writer, pass 2 fills the queue,
			// pass 3's slow line is dropped.
			p1, d1 := makePass(time.Now(), 2*time.Millisecond, 2*time.Millisecond, 2*time.Millisecond,
				600*time.Millisecond, 2*time.Millisecond) // added=8ms (le_10ms), slow
			pt.observe(p1, d1, false)
			<-startedWrite
			synctest.Wait()

			p2, d2 := makePass(time.Now(), 5*time.Millisecond, 5*time.Millisecond, 5*time.Millisecond,
				600*time.Millisecond, 5*time.Millisecond) // added=20ms (le_25ms), slow
			pt.observe(p2, d2, false)

			p3, d3 := makePass(time.Now(), 10*time.Millisecond, 10*time.Millisecond, 10*time.Millisecond,
				600*time.Millisecond, 10*time.Millisecond) // added=40ms (le_50ms), slow, dropped
			pt.observe(p3, d3, false)
			if got := pt.counts().Dropped; got != 1 {
				t.Fatalf("dropped after slow overflow = %d, want 1", got)
			}

			// End of period 1 while the queue is still full: period 1's counts
			// line cannot be queued, so its tally stays and merges into period 2.
			time.Sleep(61 * time.Second)
			p4, d4 := makePass(time.Now(), 20*time.Millisecond, 20*time.Millisecond, 20*time.Millisecond,
				10*time.Millisecond, 20*time.Millisecond) // added=80ms (le_100ms), fast
			pt.observe(p4, d4, false)
			if got := pt.counts().Dropped; got != 1 {
				t.Fatalf("dropped after unqueueable counts = %d, want 1", got)
			}

			// Unblock the writer during period 2; only the two queued slow
			// lines drain, and no counts line is written yet.
			unblock()
			synctest.Wait()
			if got := logs.with(slowPrefix); len(got) != 2 {
				t.Fatalf("slow lines after drain = %d, want 2: %v", len(got), got)
			}
			if got := logs.with(countsPrefix); len(got) != 0 {
				t.Fatalf("counts written before period 2 ended: %v", got)
			}

			time.Sleep(20 * time.Second)
			p5, d5 := makePass(time.Now(), 50*time.Millisecond, 50*time.Millisecond, 50*time.Millisecond,
				10*time.Millisecond, 50*time.Millisecond) // added=200ms (le_250ms), fast
			pt.observe(p5, d5, false)

			// End of period 2: writes one merged counts line spanning period 1
			// and period 2.
			time.Sleep(41 * time.Second)
			p6, d6 := makePass(time.Now(), 100*time.Millisecond, 100*time.Millisecond, 100*time.Millisecond,
				10*time.Millisecond, 100*time.Millisecond) // added=400ms (le_1s), fast
			pt.observe(p6, d6, false)
			synctest.Wait()

			time.Sleep(15 * time.Second)
			pt.flush()

			counts := logs.with(countsPrefix)
			if len(counts) != 2 {
				t.Fatalf("counts lines = %d, want 2: %v", len(counts), counts)
			}
			f0 := fields(t, counts[0])
			wantSeconds := strconv.FormatInt(int64(d6.Sub(d1).Seconds()), 10)
			wantMergedAdded := `{"le_10ms":1,"le_25ms":1,"le_50ms":1,"le_100ms":1,"le_250ms":1}`
			if f0["passes"] != "5" || f0["seconds"] != wantSeconds || ms(t, f0, "seconds") < 120 ||
				f0["slow"] != "3" || f0["dropped"] != "1" || f0["added"] != wantMergedAdded {
				t.Fatalf("merged counts line:\n got: %s\nwant seconds=%s passes=5 slow=3 dropped=1 added=%s",
					counts[0], wantSeconds, wantMergedAdded)
			}
			f1 := fields(t, counts[1])
			if f1["passes"] != "1" || f1["dropped"] != "0" || f1["added"] != `{"le_1s":1}` {
				t.Fatalf("period 3 counts line: %s", counts[1])
			}
			c := pt.counts()
			if c.Passes != 6 || c.Dropped != 1 || total(c.Added) != 6 {
				t.Fatalf("total counts: %+v", c)
			}
		})
	})

	t.Run("flush writes merged tally across consecutive full periods", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedWrite := make(chan struct{})
			var startOnce sync.Once
			release := make(chan struct{})
			var releaseOnce sync.Once
			unblock := func() { releaseOnce.Do(func() { close(release) }) }
			defer unblock()

			logs := &logLines{}
			blocked := func(format string, args ...any) {
				startOnce.Do(func() { close(startedWrite) })
				<-release
				logs.logf(format, args...)
			}
			pt := newPassTimer(blocked, time.Now, "0123456789abcdef", 0, time.Minute)
			pt.out = make(chan string, 1)
			pt.slow = 500 * time.Millisecond

			// Period 1: fill writer + queue with two slow passes.
			p1, d1 := makePass(time.Now(), 2*time.Millisecond, 2*time.Millisecond, 2*time.Millisecond,
				600*time.Millisecond, 2*time.Millisecond) // le_10ms
			pt.observe(p1, d1, false)
			<-startedWrite
			synctest.Wait()

			p2, d2 := makePass(time.Now(), 5*time.Millisecond, 5*time.Millisecond, 5*time.Millisecond,
				600*time.Millisecond, 5*time.Millisecond) // le_25ms
			pt.observe(p2, d2, false)

			// End of period 1 and period 2 both find the queue full.
			time.Sleep(61 * time.Second)
			p3, d3 := makePass(time.Now(), 20*time.Millisecond, 20*time.Millisecond, 20*time.Millisecond,
				10*time.Millisecond, 20*time.Millisecond) // le_100ms
			pt.observe(p3, d3, false)

			time.Sleep(61 * time.Second)
			p4, d4 := makePass(time.Now(), 50*time.Millisecond, 50*time.Millisecond, 50*time.Millisecond,
				10*time.Millisecond, 50*time.Millisecond) // le_250ms
			pt.observe(p4, d4, false)

			flushed := make(chan struct{})
			go func() {
				pt.flush()
				close(flushed)
			}()
			stillHeld(t, flushed, "flush returned while writer was blocked")
			unblock()
			atOnce(t, flushed, "flush did not return after unblock")

			counts := logs.with(countsPrefix)
			if len(counts) != 1 {
				t.Fatalf("counts lines = %d, want 1: %v", len(counts), counts)
			}
			f := fields(t, counts[0])
			wantAdded := `{"le_10ms":1,"le_25ms":1,"le_100ms":1,"le_250ms":1}`
			if f["passes"] != "4" || ms(t, f, "seconds") < 120 || f["dropped"] != "0" || f["added"] != wantAdded {
				t.Fatalf("flushed merged counts: %s", counts[0])
			}
		})
	})
}

type blockedSyncWriter struct {
	mu        sync.Mutex
	lines     []string
	entered   chan struct{}
	enterOnce sync.Once
	release   <-chan struct{}
}

func (w *blockedSyncWriter) Write(p []byte) (int, error) {
	w.enterOnce.Do(func() { close(w.entered) })
	<-w.release
	w.mu.Lock()
	w.lines = append(w.lines, string(p))
	w.mu.Unlock()
	return len(p), nil
}

func (w *blockedSyncWriter) all() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return strings.Join(w.lines, "")
}

func TestProxyErrorLogDoesNotBlockRequests(t *testing.T) {
	t.Run("blocked destination never holds requests and reports drops on drain", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedWrite := make(chan struct{})
			var startOnce sync.Once
			release := make(chan struct{})
			var releaseOnce sync.Once
			unblock := func() { releaseOnce.Do(func() { close(release) }) }
			defer unblock()

			logs := &logLines{}
			blocked := func(format string, args ...any) {
				startOnce.Do(func() { close(startedWrite) })
				<-release
				logs.logf(format, args...)
			}
			h, _ := newTimedHarness(t, timedOpts{logf: blocked})
			// Keep pass timers quiet so only the proxy ErrorLog writes.
			h.edge.passes.slow = time.Hour
			h.edge.settlePasses.slow = time.Hour
			h.edge.heartbeatPasses.slow = time.Hour
			h.edge.proxyErrors.cap = 1
			h.respond = func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusPaymentRequired)
				_, _ = w.Write([]byte(`{"error":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}

			returned := make(chan struct{}, 4)
			server, pl := newPipeServer(10201, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer func() { returned <- struct{}{} }()
				h.edge.ServeHTTP(w, r)
			}))
			t.Cleanup(server.Close)
			t.Cleanup(unblock)
			h.server = server
			clientTr := &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: pl.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{
				Timeout:   time.Minute,
				Transport: clientTr,
			}
			sendAborted := func() error {
				resp, err := client.Do(h.signedRequest(t, context.Background()))
				if err != nil {
					return err
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				<-returned
				return nil
			}

			var reqErr error
			atNoCost(t, "four aborted requests with blocked proxy ErrorLog", func() {
				if reqErr = sendAborted(); reqErr != nil {
					return
				}
				<-startedWrite
				synctest.Wait()
				// Request 2 fills the 1-line queue; requests 3 and 4 drop.
				for range 3 {
					if reqErr = sendAborted(); reqErr != nil {
						return
					}
				}
			})
			if reqErr != nil {
				t.Fatal(reqErr)
			}

			// Unblock before FlushPasses: the dropped line must appear on drain.
			unblock()
			synctest.Wait()
			if got := logs.with("httputil: ReverseProxy read error during body copy:"); len(got) != 2 {
				t.Fatalf("proxy error lines = %d, want 2: %v", len(got), logs.all())
			}
			dropped := logs.with(proxyErrorDroppedPrefix)
			if len(dropped) != 1 || dropped[0] != proxyErrorDroppedPrefix+"2" {
				t.Fatalf("dropped lines on drain = %v, want [%s2]", dropped, proxyErrorDroppedPrefix)
			}

			// FlushPasses must not emit a duplicate dropped line.
			h.edge.FlushPasses()
			if got := logs.with(proxyErrorDroppedPrefix); len(got) != 1 {
				t.Fatalf("dropped lines after FlushPasses = %v, want 1", got)
			}
		})
	})

	t.Run("FlushPasses drains proxy error backlog and reports drops", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			startedWrite := make(chan struct{})
			var startOnce sync.Once
			release := make(chan struct{})
			var releaseOnce sync.Once
			unblock := func() { releaseOnce.Do(func() { close(release) }) }
			defer unblock()

			logs := &logLines{}
			blocked := func(format string, args ...any) {
				line := fmt.Sprintf(format, args...)
				if strings.HasPrefix(line, "proxy copy error ") {
					startOnce.Do(func() { close(startedWrite) })
					<-release
				}
				logs.logf("%s", line)
			}
			h, _ := newTimedHarness(t, timedOpts{logf: blocked})
			if h.edge.proxy.ErrorLog == nil {
				t.Fatal("proxy ErrorLog is nil")
			}
			h.edge.proxyErrors.cap = 1

			h.edge.proxy.ErrorLog.Printf("proxy copy error 1")
			<-startedWrite
			synctest.Wait()
			h.edge.proxy.ErrorLog.Printf("proxy copy error 2")
			h.edge.proxy.ErrorLog.Printf("proxy copy error 3")
			h.edge.proxy.ErrorLog.Printf("proxy copy error 4")

			flushed := make(chan struct{})
			go func() {
				h.edge.FlushPasses()
				close(flushed)
			}()
			stillHeld(t, flushed, "FlushPasses returned with proxy ErrorLog writer held")
			if len(logs.with(totalPrefix)) != 2 || len(logs.with(settleTotalPrefix)) != 2 ||
				len(logs.with(heartbeatTotalPrefix)) != 2 {
				t.Fatalf("expected start and final pass totals before proxy error drain: %v", logs.all())
			}
			unblock()
			atOnce(t, flushed, "FlushPasses did not return after unblock")

			if got := logs.with("proxy copy error "); len(got) != 2 {
				t.Fatalf("proxy error lines = %v, want 2", got)
			}
			dropped := logs.with(proxyErrorDroppedPrefix)
			if len(dropped) != 1 || dropped[0] != proxyErrorDroppedPrefix+"2" {
				t.Fatalf("dropped lines at FlushPasses = %v, want [%s2]", dropped, proxyErrorDroppedPrefix)
			}
			// A write after FlushPasses does not block or spawn a writer.
			atNoCost(t, "ErrorLog write after FlushPasses", func() {
				h.edge.proxy.ErrorLog.Printf("proxy copy error after flush")
			})
		})
	})

	t.Run("blocked default timing writer does not block proxy errors", func(t *testing.T) {
		release := make(chan struct{})
		var releaseOnce sync.Once
		unblock := func() { releaseOnce.Do(func() { close(release) }) }

		bw := &blockedSyncWriter{entered: make(chan struct{}), release: release}
		origOut := log.Writer()
		t.Cleanup(func() { log.SetOutput(origOut) })
		log.SetOutput(bw)

		public, private, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		b := &boots{by: map[string]Boot{"boot-1": {Kid: "boot-1", PublicKey: public, Verified: true}}}

		var abortUpstream atomic.Bool
		upstream, upPipe := newPipeServer(10202, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			if abortUpstream.Load() {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusPaymentRequired)
				_, _ = w.Write([]byte(`{"error":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		}))
		target, err := url.Parse(upstream.URL)
		if err != nil {
			t.Fatal(err)
		}
		upTr := &http.Transport{DisableCompression: true, DialContext: upPipe.dial}

		// Logf is nil, so New writes pass timing through a logger of its own on
		// the standard logger's writer.
		e, err := New(Config{Token: token, Upstream: target, Boots: b, Transport: upTr})
		if err != nil {
			t.Fatal(err)
		}
		e.passes.slow = -1
		e.proxyErrors.cap = 1

		returned := make(chan struct{}, 8)
		server, edgePipe := newPipeServer(10203, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			defer func() { returned <- struct{}{} }()
			e.ServeHTTP(w, r)
		}))
		clientTr := &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: edgePipe.dial}
		client := &http.Client{Timeout: 30 * time.Second, Transport: clientTr}

		// LIFO cleanup order: unblock runs first so server.Close and
		// FlushPasses cannot wedge even if the test fails early.
		t.Cleanup(e.FlushPasses)
		t.Cleanup(upstream.Close)
		t.Cleanup(server.Close)
		t.Cleanup(upTr.CloseIdleConnections)
		t.Cleanup(clientTr.CloseIdleConnections)
		t.Cleanup(unblock)

		newReq := func() *http.Request {
			req, err := http.NewRequest(http.MethodPost, server.URL+authorizePath, strings.NewReader(authorizeBody))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set(TokenHeader, token)
			sig := ed25519.Sign(private, Digest(http.MethodPost, authorizePath, []byte(authorizeBody)))
			req.Header.Set(BootHeader, "kid=boot-1,sig="+base64.RawURLEncoding.EncodeToString(sig))
			return req
		}

		// Pass 1 logs a slow line through the default timing writer, which
		// holds the timing logger's own lock while it blocks inside bw.Write.
		resp, err := client.Do(newReq())
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		<-returned
		select {
		case <-bw.entered:
		case <-time.After(15 * time.Second):
			t.Fatal("default timing writer did not enter its blocked writer")
		}

		// With the timing line held, four aborted requests trigger
		// ReverseProxy body-copy error logs on the standard logger; none may
		// block.
		abortUpstream.Store(true)
		for i := range 4 {
			done := make(chan error, 1)
			go func() {
				r, err := client.Do(newReq())
				if err != nil {
					done <- err
					return
				}
				_, _ = io.ReadAll(r.Body)
				_ = r.Body.Close()
				<-returned
				done <- nil
			}()
			select {
			case err := <-done:
				if err != nil {
					t.Fatalf("aborted request %d failed: %v", i+1, err)
				}
			case <-time.After(15 * time.Second):
				t.Fatalf("aborted request %d blocked while the timing writer was held", i+1)
			}
		}

		unblock()
		e.FlushPasses()
		all := bw.all()
		if !strings.Contains(all, slowPrefix) {
			t.Fatalf("standard logger missing timing line: %s", all)
		}
		if !strings.Contains(all, "httputil: ReverseProxy read error during body copy:") {
			t.Fatalf("standard logger missing proxy error line: %s", all)
		}
		m := regexp.MustCompile(regexp.QuoteMeta(proxyErrorDroppedPrefix) + `(\d+)`).FindStringSubmatch(all)
		if m == nil {
			t.Fatalf("standard logger missing proxy error dropped line: %s", all)
		}
		dropped, err := strconv.Atoi(m[1])
		if err != nil || dropped < 2 {
			t.Fatalf("proxy error dropped = %q, want >= 2 (all=%s)", m[1], all)
		}
	})
}

type slowChunkReader struct {
	chunks [][]byte
	delays []time.Duration
	index  int
}

func (r *slowChunkReader) Read(p []byte) (int, error) {
	if r.index >= len(r.chunks) {
		return 0, io.EOF
	}
	if r.index < len(r.delays) && r.delays[r.index] > 0 {
		time.Sleep(r.delays[r.index])
	}
	n := copy(p, r.chunks[r.index])
	if n < len(r.chunks[r.index]) {
		r.chunks[r.index] = r.chunks[r.index][n:]
		r.delays[r.index] = 0
		return n, nil
	}
	r.index++
	return n, nil
}

func (r *slowChunkReader) Close() error { return nil }

func TestPassTotalsWrittenEveryMinuteAndLastOnShutdown(t *testing.T) {
	t.Run("minute writer runs without settles or heartbeats config and writes last=1 on FlushPasses", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var dialDelay atomic.Int64
			var failDial atomic.Bool
			var pyHandler atomic.Pointer[func(http.ResponseWriter, *http.Request)]
			setPy := func(fn func(http.ResponseWriter, *http.Request)) { pyHandler.Store(&fn) }
			setPy(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			})

			upstream, upPipe := newPipeServer(10301, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				(*pyHandler.Load())(w, r)
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			var clockMu sync.Mutex
			now := time.UnixMilli(1_788_307_140_000).UTC()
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

			tr := &http.Transport{
				DisableCompression:  true,
				MaxIdleConnsPerHost: 16,
				DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
					if d := time.Duration(dialDelay.Load()); d > 0 {
						time.Sleep(d)
						clockMu.Lock()
						now = now.Add(d)
						clockMu.Unlock()
					}
					if failDial.Load() {
						return nil, errors.New("refused")
					}
					return upPipe.dial(ctx, network, addr)
				},
			}
			t.Cleanup(tr.CloseIdleConnections)

			logs := &logLines{}
			// No Settles, Heartbeats, Snapshot, Policy, Decide or DecideShadow.
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Clock:     getClock,
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			if len(e.process) != 16 {
				t.Fatalf("process id %q, want 16 hex chars", e.process)
			}
			if _, err := hex.DecodeString(e.process); err != nil {
				t.Fatalf("process id %q is not hex: %v", e.process, err)
			}

			srv, edgePipe := newPipeServer(10302, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			setClock(time.UnixMilli(1_788_307_140_250).UTC())
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				e.Run(runCtx)
				close(runDone)
			}()
			t.Cleanup(func() {
				cancelRun()
				<-runDone
				e.FlushPasses()
			})

			send := func(path, body string) {
				req, err := http.NewRequest(http.MethodPost, srv.URL+path, strings.NewReader(body))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(TokenHeader, token)
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
			}

			zeroTotals := `{"passes":0,"aborted":0,"cut":0,"added":{"le_5ms":0,"le_10ms":0,"le_25ms":0,"le_50ms":0,` +
				`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{}}`

			// Start line: captured at creation and written at once when Run starts,
			// before any minute passes.
			synctest.Wait()
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				want := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 1 || got[0] != want {
					t.Fatalf("start line %q:\n got: %v\nwant: [%s]", prefix, got, want)
				}
				t.Log(got[0])
			}

			// Minute 1: idle process writes all three totals lines with zeros
			// and the creation started_ms, and writes no period counts line.
			setClock(time.UnixMilli(1_788_307_200_000).UTC())
			time.Sleep(time.Minute)
			synctest.Wait()

			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				want := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307200000 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 2 || got[1] != want {
					t.Fatalf("minute 1 %q:\n got: %v\nwant: %s", prefix, got, want)
				}
			}
			for _, prefix := range []string{countsPrefix, settleCountsPrefix, heartbeatCountsPrefix} {
				if got := logs.with(prefix); len(got) != 0 {
					t.Fatalf("idle minute wrote period counts %q: %v", prefix, got)
				}
			}

			// Send passes across all three timers with different statuses, an
			// abort, a Python 502 and unreached passes (status "none").
			// Authorize 1: 200 fast (le_5ms).
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
			send(authorizePath, authorizeBody)
			// Authorize 2: 402 aborted mid-body (le_5ms, status 402, aborted=1).
			setPy(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusPaymentRequired)
				_, _ = w.Write([]byte(`{"error":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			})
			send(authorizePath, authorizeBody)
			// Authorize 3: unreached after 20 ms dial failure (le_25ms, status "none").
			tr.CloseIdleConnections()
			dialDelay.Store(int64(20 * time.Millisecond))
			failDial.Store(true)
			send(authorizePath, authorizeBody)
			failDial.Store(false)
			dialDelay.Store(0)

			// Settle 1: 200 fast (le_5ms).
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
			send(settlePath, `{}`)
			// Settle 2: 202 on a fresh 30 ms dial (le_50ms).
			tr.CloseIdleConnections()
			dialDelay.Store(int64(30 * time.Millisecond))
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusAccepted) })
			send(settlePath, `{}`)
			dialDelay.Store(0)
			// Settle 3: Python returns 502 (le_5ms, status "502").
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusBadGateway) })
			send(settlePath, `{}`)
			// Settle 4: unreached after 20 ms dial failure (le_25ms, status "none").
			tr.CloseIdleConnections()
			dialDelay.Store(int64(20 * time.Millisecond))
			failDial.Store(true)
			send(settlePath, `{}`)
			failDial.Store(false)
			dialDelay.Store(0)

			// Heartbeat 1: 200 fast (le_5ms).
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
			send(heartbeatPath, `{}`)
			// Heartbeat 2: 503 on a fresh 120 ms dial (le_250ms).
			tr.CloseIdleConnections()
			dialDelay.Store(int64(120 * time.Millisecond))
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) })
			send(heartbeatPath, `{}`)
			dialDelay.Store(0)
			synctest.Wait()

			// Minute 2: cumulative totals reflect all passes so far.
			setClock(time.UnixMilli(1_788_307_260_000).UTC())
			time.Sleep(time.Minute)
			synctest.Wait()

			wantAuth2 := `{"passes":3,"aborted":1,"cut":2,"added":{"le_5ms":2,"le_10ms":0,"le_25ms":1,"le_50ms":0,` +
				`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1,"402":1,"none":1}}`
			wantSettle2 := `{"passes":4,"aborted":0,"cut":1,"added":{"le_5ms":2,"le_10ms":0,"le_25ms":1,"le_50ms":1,` +
				`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":1,"202":1,"502":1,"none":1}}`
			wantHB2 := `{"passes":2,"aborted":0,"cut":0,"added":{"le_5ms":1,"le_10ms":0,"le_25ms":0,"le_50ms":0,` +
				`"le_100ms":0,"le_250ms":1,"le_1s":0,"gt_1s":0},"status":{"200":1,"503":1}}`
			for _, tc := range []struct {
				prefix string
				want   string
			}{
				{totalPrefix, wantAuth2},
				{settleTotalPrefix, wantSettle2},
				{heartbeatTotalPrefix, wantHB2},
			} {
				got := logs.with(tc.prefix)
				wantLine := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307260000 totals=%s",
					tc.prefix, e.process, tc.want)
				if len(got) != 3 || got[2] != wantLine {
					t.Fatalf("minute 2 %q:\n got: %v\nwant: %s", tc.prefix, got, wantLine)
				}
				var parsed struct {
					Passes  int64            `json:"passes"`
					Aborted int64            `json:"aborted"`
					Cut     int64            `json:"cut"`
					Added   map[string]int64 `json:"added"`
					Status  map[string]int64 `json:"status"`
				}
				if err := json.Unmarshal([]byte(tc.want), &parsed); err != nil {
					t.Fatal(err)
				}
				if total(parsed.Added) != parsed.Passes || total(parsed.Status) != parsed.Passes {
					t.Fatalf("%s invariant broken: %+v", tc.prefix, parsed)
				}
			}

			// Minute 3 (idle): totals repeat whole without resetting.
			setClock(time.UnixMilli(1_788_307_320_000).UTC())
			time.Sleep(time.Minute)
			synctest.Wait()
			for _, tc := range []struct {
				prefix string
				want   string
			}{
				{totalPrefix, wantAuth2},
				{settleTotalPrefix, wantSettle2},
				{heartbeatTotalPrefix, wantHB2},
			} {
				got := logs.with(tc.prefix)
				wantLine := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307320000 totals=%s",
					tc.prefix, e.process, tc.want)
				if len(got) != 4 || got[3] != wantLine {
					t.Fatalf("minute 3 %q:\n got: %v\nwant: %s", tc.prefix, got, wantLine)
				}
			}

			// One more pass per timer after the last minute tick, then stop Run
			// and flush at shutdown.
			setPy(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
			send(authorizePath, authorizeBody)
			send(settlePath, `{}`)
			send(heartbeatPath, `{}`)
			synctest.Wait()

			cancelRun()
			<-runDone
			setClock(time.UnixMilli(1_788_307_350_000).UTC())
			e.FlushPasses()

			wantAuthLast := `{"passes":4,"aborted":1,"cut":2,"added":{"le_5ms":3,"le_10ms":0,"le_25ms":1,"le_50ms":0,` +
				`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":2,"402":1,"none":1}}`
			wantSettleLast := `{"passes":5,"aborted":0,"cut":1,"added":{"le_5ms":3,"le_10ms":0,"le_25ms":1,"le_50ms":1,` +
				`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{"200":2,"202":1,"502":1,"none":1}}`
			wantHBLast := `{"passes":3,"aborted":0,"cut":0,"added":{"le_5ms":2,"le_10ms":0,"le_25ms":0,"le_50ms":0,` +
				`"le_100ms":0,"le_250ms":1,"le_1s":0,"gt_1s":0},"status":{"200":2,"503":1}}`
			for _, tc := range []struct {
				prefix string
				want   string
			}{
				{totalPrefix, wantAuthLast},
				{settleTotalPrefix, wantSettleLast},
				{heartbeatTotalPrefix, wantHBLast},
			} {
				got := logs.with(tc.prefix)
				wantLine := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=1 at_ms=1788307350000 totals=%s",
					tc.prefix, e.process, tc.want)
				if len(got) != 5 || got[4] != wantLine {
					t.Fatalf("last=1 %q:\n got: %v\nwant: %s", tc.prefix, got, wantLine)
				}
			}

			// After last=1, neither another FlushPasses nor flushTotals writes a
			// totals line.
			e.FlushPasses()
			e.passes.flushTotals(false)
			e.settlePasses.flushTotals(false)
			e.heartbeatPasses.flushTotals(false)
			e.passes.flushTotals(true)
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				if got := logs.with(prefix); len(got) != 5 {
					t.Fatalf("totals written after last=1 for %q: %v", prefix, got)
				}
			}
		})
	})

	t.Run("slow periodic totals write never blocks observe and holds flushMu across logf", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var blockPeriodic atomic.Bool
			inWrite := make(chan struct{})
			var enterOnce sync.Once
			release := make(chan struct{})
			unblock := sync.OnceFunc(func() { close(release) })
			defer unblock()

			logs := &logLines{}
			logf := func(format string, args ...any) {
				line := fmt.Sprintf(format, args...)
				if blockPeriodic.Load() && strings.HasPrefix(line, totalPrefix) && strings.Contains(line, " last=0 ") {
					enterOnce.Do(func() {
						close(inWrite)
						<-release
					})
				}
				logs.logf("%s", line)
			}
			pt := newPassTimer(logf, time.Now, "0123456789abcdef", 0, time.Minute)
			pt.slow = time.Hour
			e := &Edge{passes: pt}

			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				e.Run(runCtx)
				close(runDone)
			}()
			defer func() {
				unblock()
				cancelRun()
				<-runDone
			}()

			// Wait for the startup write to complete, then block the first
			// periodic minute write rather than the startup write.
			synctest.Wait()
			if got := logs.with(totalPrefix); len(got) != 1 || !strings.Contains(got[0], " last=0 ") {
				t.Fatalf("startup totals = %v, want 1 start line", got)
			}

			blockPeriodic.Store(true)
			time.Sleep(time.Minute)
			<-inWrite

			// flushMu is held across logf so a concurrent flush cannot overtake
			// this write, while mu is free so observe never waits on a slow log.
			if pt.flushMu.TryLock() {
				pt.flushMu.Unlock()
				t.Fatal("flushMu was not held during periodic flushTotals log write")
			}
			atNoCost(t, "observe during blocked periodic flushTotals", func() {
				p := idlePass(time.Now())
				p.status = http.StatusOK
				pt.observe(p, time.Now(), false)
			})

			cancelRun()
			synctest.Wait()
			select {
			case <-runDone:
				t.Fatal("Run returned while periodic flushTotals was still in flight")
			default:
			}

			unblock()
			atOnce(t, runDone, "Run did not return after periodic flushTotals unblocked")
			e.FlushPasses()

			got := logs.with(totalPrefix)
			if len(got) != 3 || !strings.Contains(got[0], " last=0 ") ||
				!strings.Contains(got[1], " last=0 ") || !strings.Contains(got[2], " last=1 ") {
				t.Fatalf("totals order: %v", got)
			}
			if !strings.Contains(got[0], `"passes":0`) || !strings.Contains(got[1], `"passes":0`) ||
				!strings.Contains(got[2], `"passes":1`) {
				t.Fatalf("totals counts across flush: %v", got)
			}
		})
	})
}

func TestPassTotalsShareProcessIDWithSettles(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		resp, _ := h.post(t, base.Body, nil)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("settle status = %d", resp.StatusCode)
		}
		h.waitInflight()
		synctest.Wait()
		h.edge.WaitSettles(context.Background())
		h.edge.FlushPasses()

		settleTotals := h.logs.with(settlesTotalPrefix)
		if len(settleTotals) != 1 {
			t.Fatalf("settles total lines: %v", settleTotals)
		}
		wantProc := fields(t, settleTotals[0])["process"]
		if len(wantProc) != 16 {
			t.Fatalf("settles process id %q, want 16 hex chars", wantProc)
		}
		wantStarted := strconv.FormatInt(h.clock.now().UnixMilli(), 10)
		for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
			got := h.logs.with(prefix)
			if len(got) != 2 || !strings.Contains(got[0], " last=0 ") || !strings.Contains(got[1], " last=1 ") {
				t.Fatalf("%q lines = %v, want start and final lines", prefix, got)
			}
			for _, line := range got {
				f := fields(t, line)
				if f["process"] != wantProc || f["started_ms"] != wantStarted {
					t.Fatalf("%q process=%q started_ms=%q, want process=%q started_ms=%q",
						prefix, f["process"], f["started_ms"], wantProc, wantStarted)
				}
			}
		}
	})
}

func TestPassTotalsTakeTimeUnderCountsLock(t *testing.T) {
	at := time.UnixMilli(1_788_307_200_456)
	for _, tc := range []struct {
		name   string
		prefix string
		make   func(func(string, ...any), func() time.Time, string, int64, time.Duration) *passTimer
	}{
		{"authorize", totalPrefix, newPassTimer},
		{"settle", settleTotalPrefix, newSettlePassTimer},
		{"heartbeat", heartbeatTotalPrefix, newHeartbeatPassTimer},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				logs := &logLines{}
				var held []bool
				var pt *passTimer
				pt = tc.make(logs.logf, func() time.Time {
					free := pt.mu.TryLock()
					if free {
						pt.mu.Unlock()
					}
					held = append(held, !free)
					return at
				}, "0123456789abcdef", 1_788_307_100_000, time.Minute)
				pt.flushTotals(false)
				pt.flush()
				lines := logs.with(tc.prefix)
				if !slices.Equal(held, []bool{true, true}) || len(lines) != 3 ||
					fields(t, lines[0])["at_ms"] != "1788307100000" ||
					fields(t, lines[1])["at_ms"] != "1788307200456" ||
					fields(t, lines[2])["at_ms"] != "1788307200456" ||
					fields(t, lines[0])["started_ms"] != "1788307100000" ||
					fields(t, lines[1])["started_ms"] != "1788307100000" ||
					fields(t, lines[2])["started_ms"] != "1788307100000" {
					t.Fatalf("lock held=%v lines=%v", held, lines)
				}
			})
		})
	}
}

func TestSlowCallerBodyIsExcludedFromAdded(t *testing.T) {
	sendSlowChunked := func(t *testing.T, client *http.Client, targetURL, body string,
		headers map[string]string, bodyDelay time.Duration) *http.Response {
		t.Helper()
		pr, pw := io.Pipe()
		req, err := http.NewRequest(http.MethodPost, targetURL, pr)
		if err != nil {
			t.Fatal(err)
		}
		req.ContentLength = -1
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		type result struct {
			resp *http.Response
			err  error
		}
		done := make(chan result, 1)
		go func() {
			resp, err := client.Do(req)
			done <- result{resp: resp, err: err}
		}()
		mid := len(body) / 2
		if _, err := pw.Write([]byte(body[:mid])); err != nil {
			t.Fatal(err)
		}
		synctest.Wait()
		time.Sleep(bodyDelay)
		if _, err := pw.Write([]byte(body[mid:])); err != nil {
			t.Fatal(err)
		}
		_ = pw.Close()
		res := <-done
		if res.err != nil {
			t.Fatal(res.err)
		}
		return res.resp
	}

	t.Run("authorize boot check preread with slow chunked body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{pythonDelay: 20 * time.Millisecond})
			headers := map[string]string{
				TokenHeader: token,
				BootHeader:  h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)),
			}
			resp := sendSlowChunked(t, h.client, h.server.URL+authorizePath, authorizeBody, headers, 1500*time.Millisecond)
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			waitPasses(t, h, logs, 1, 1)
			h.edge.FlushPasses()

			f := fields(t, logs.with(slowPrefix)[0])
			if ms(t, f, "total_ms") != 1520 || ms(t, f, "edge_ms") != 1500 ||
				ms(t, f, "body_ms") != 1500 || ms(t, f, "python_ms") != 20 {
				t.Fatalf("authorize preread slow line: %v", f)
			}
			counts := logs.with(countsPrefix)
			if len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_5ms":1}` {
				t.Fatalf("authorize preread counts: %v", counts)
			}
			totals := logs.with(totalPrefix)
			if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") ||
				!strings.Contains(totals[1], " last=1 ") || !strings.Contains(totals[1], `"added":{"le_5ms":1,"le_10ms":0,`) {
				t.Fatalf("authorize preread totals: %v", totals)
			}
		})
	})

	t.Run("authorize unsigned transport stream with slow chunked body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{pythonDelay: 20 * time.Millisecond})
			resp := sendSlowChunked(t, h.client, h.server.URL+authorizePath, authorizeBody,
				map[string]string{TokenHeader: token}, 1500*time.Millisecond)
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			waitPasses(t, h, logs, 1, 1)
			h.edge.FlushPasses()

			f := fields(t, logs.with(slowPrefix)[0])
			if ms(t, f, "total_ms") != 1520 || ms(t, f, "write_ms") != 1500 ||
				ms(t, f, "body_ms") != 1500 || ms(t, f, "python_ms") != 20 {
				t.Fatalf("authorize streamed slow line: %v", f)
			}
			if counts := logs.with(countsPrefix); len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_5ms":1}` {
				t.Fatalf("authorize streamed counts: %v", counts)
			}
		})
	})

	t.Run("declared Content-Length slow body through endAtLength on preread and stream", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{pythonDelay: 20 * time.Millisecond})
			mid := len(authorizeBody) / 2

			// 1. Pre-read path (boot header present).
			req1 := httptest.NewRequest(http.MethodPost, "http://edge.internal"+authorizePath, &slowChunkReader{
				chunks: [][]byte{[]byte(authorizeBody[:mid]), []byte(authorizeBody[mid:])},
				delays: []time.Duration{400 * time.Millisecond, 1100 * time.Millisecond},
			})
			req1.ContentLength = int64(len(authorizeBody))
			req1.Header.Set(TokenHeader, token)
			req1.Header.Set(BootHeader, h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)))
			rec1 := httptest.NewRecorder()
			h.edge.ServeHTTP(rec1, req1)
			if rec1.Code != http.StatusPaymentRequired {
				t.Fatalf("declared length preread status = %d", rec1.Code)
			}

			// 2. Transport-streamed path (no boot header).
			req2 := httptest.NewRequest(http.MethodPost, "http://edge.internal"+authorizePath, &slowChunkReader{
				chunks: [][]byte{[]byte(authorizeBody[:mid]), []byte(authorizeBody[mid:])},
				delays: []time.Duration{600 * time.Millisecond, 900 * time.Millisecond},
			})
			req2.ContentLength = int64(len(authorizeBody))
			req2.Header.Set(TokenHeader, token)
			rec2 := httptest.NewRecorder()
			h.edge.ServeHTTP(rec2, req2)
			if rec2.Code != http.StatusPaymentRequired {
				t.Fatalf("declared length stream status = %d", rec2.Code)
			}

			waitPasses(t, h, logs, 2, 2)
			h.edge.FlushPasses()
			for i, line := range logs.with(slowPrefix) {
				f := fields(t, line)
				if ms(t, f, "total_ms") != 1520 || ms(t, f, "body_ms") != 1500 || ms(t, f, "python_ms") != 20 {
					t.Fatalf("pass %d slow line: %v", i, f)
				}
			}
			if counts := logs.with(countsPrefix); len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_5ms":2}` {
				t.Fatalf("declared length counts: %v", counts)
			}
		})
	})

	t.Run("settle answering preread and comparison stream with slow body", func(t *testing.T) {
		base := settleVectorNamed(t, "chat_stream_minimal")
		for _, answering := range []bool{true, false} {
			name := "compare_stream"
			if answering {
				name = "answering_preread"
			}
			t.Run(name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					var polMod func(*routingsnapshot.EdgePolicy)
					if answering {
						polMod = func(p *routingsnapshot.EdgePolicy) {
							ws := []string{base.Row.WorkspaceID}
							p.FastpathEdgeSettles.AnswerWorkspaces = &ws
						}
					}
					h := newSettleHarness(t, base, func(cfg *Config) {
						orig := cfg.Clock()
						start := time.Now()
						cfg.Clock = func() time.Time { return orig.Add(time.Since(start)) }
					}, polMod, nil)
					h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
						return frontdoor.TerminalAnswer{Status: frontdoor.Busy}, "busy"
					}
					h.setPython(func(w http.ResponseWriter, _ *http.Request) {
						time.Sleep(20 * time.Millisecond)
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(base.Expect.Ask.Won))
					})

					resp := sendSlowChunked(t, h.client, h.server.URL+settlePath, base.Body, map[string]string{
						TokenHeader:          token,
						"Content-Type":       "application/json",
						settlementModeHeader: "async-v1",
					}, 1500*time.Millisecond)
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					if resp.StatusCode != http.StatusOK {
						t.Fatalf("settle status = %d", resp.StatusCode)
					}
					h.waitInflight()
					synctest.Wait()
					h.edge.FlushPasses()

					slowLines := h.logs.with(settleSlowPrefix)
					if len(slowLines) != 1 {
						t.Fatalf("settle slow lines: %v", slowLines)
					}
					f := fields(t, slowLines[0])
					if ms(t, f, "total_ms") != 1520 || ms(t, f, "body_ms") != 1500 || ms(t, f, "python_ms") != 20 {
						t.Fatalf("settle slow line: %v", f)
					}
					if answering && ms(t, f, "edge_ms") != 1500 {
						t.Fatalf("answering settle edge_ms = %s, want 1500", f["edge_ms"])
					}
					if !answering && ms(t, f, "write_ms") != 1500 {
						t.Fatalf("stream settle write_ms = %s, want 1500", f["write_ms"])
					}
					counts := h.logs.with(settleCountsPrefix)
					if len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_5ms":1}` {
						t.Fatalf("settle counts: %v", counts)
					}
				})
			})
		}
	})

	t.Run("heartbeat transport stream and boot check preread with slow body", func(t *testing.T) {
		vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
		row := vec.Row.toSettleRow(t)
		pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
		for _, noRules := range []bool{false, true} {
			name := "transport_stream"
			if noRules {
				name = "boot_check_preread"
			}
			t.Run(name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					upstream, upPipe := newPipeServer(10311, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						_, _ = io.ReadAll(r.Body)
						time.Sleep(20 * time.Millisecond)
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(pyBody))
					}))
					t.Cleanup(upstream.Close)
					upTr := &http.Transport{DisableCompression: true, DialContext: upPipe.dial}
					t.Cleanup(upTr.CloseIdleConnections)

					h := newHeartbeatHarness(t, hbOpts{transport: upTr, noRules: noRules})
					origClock := h.clock()
					bubbleStart := time.Now()
					h.edge.heartbeatPasses.clock = func() time.Time { return origClock.Add(time.Since(bubbleStart)) }
					h.rows.by[row.AuthorizationID] = row
					edgeSrv, edgePipe := newPipeServer(10312, false, nil, h.edge)
					t.Cleanup(edgeSrv.Close)
					clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
					t.Cleanup(clientTr.CloseIdleConnections)
					client := &http.Client{Transport: clientTr}

					resp := sendSlowChunked(t, client, edgeSrv.URL+heartbeatPath, vec.RequestBody, map[string]string{
						TokenHeader:    hbTestToken,
						"Content-Type": "application/json",
						BootHeader:     hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)),
					}, 1500*time.Millisecond)
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					if resp.StatusCode != http.StatusOK {
						t.Fatalf("heartbeat status = %d", resp.StatusCode)
					}
					h.waitInflight()
					synctest.Wait()
					h.edge.FlushPasses()

					slowLines := h.logs.with(heartbeatSlowPrefix)
					if len(slowLines) != 1 {
						t.Fatalf("heartbeat slow lines: %v", slowLines)
					}
					f := fields(t, slowLines[0])
					if ms(t, f, "total_ms") != 1520 || ms(t, f, "body_ms") != 1500 || ms(t, f, "python_ms") != 20 {
						t.Fatalf("heartbeat slow line: %v", f)
					}
					if noRules && ms(t, f, "edge_ms") != 1500 {
						t.Fatalf("preread heartbeat edge_ms = %s, want 1500", f["edge_ms"])
					}
					if !noRules && ms(t, f, "write_ms") != 1500 {
						t.Fatalf("stream heartbeat write_ms = %s, want 1500", f["write_ms"])
					}
					counts := h.logs.with(heartbeatCountsPrefix)
					if len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_5ms":1}` {
						t.Fatalf("heartbeat counts: %v", counts)
					}
				})
			})
		}
	})

	t.Run("real edge overhead stays in added when body is slow or fast", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			// Slow body (1500 ms) plus 80 ms dial plus 200 ms Python -> added = 80 ms (le_100ms).
			h, logs := newTimedHarness(t, timedOpts{dialDelay: 80 * time.Millisecond, pythonDelay: 200 * time.Millisecond})
			headers := map[string]string{
				TokenHeader: token,
				BootHeader:  h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)),
			}
			resp := sendSlowChunked(t, h.client, h.server.URL+authorizePath, authorizeBody, headers, 1500*time.Millisecond)
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			waitPasses(t, h, logs, 1, 1)
			h.edge.FlushPasses()

			f := fields(t, logs.with(slowPrefix)[0])
			if ms(t, f, "total_ms") != 1780 || ms(t, f, "body_ms") != 1500 ||
				ms(t, f, "conn_ms") != 80 || ms(t, f, "python_ms") != 200 {
				t.Fatalf("mixed slow line: %v", f)
			}
			if counts := logs.with(countsPrefix); len(counts) != 1 || fields(t, counts[0])["added"] != `{"le_100ms":1}` {
				t.Fatalf("mixed counts: %v", counts)
			}
		})

		bubble.Test(t, func(t *testing.T) {
			// Negative control: fast body (0 ms) with slow 1500 ms dial -> body_ms=0, added=gt_1s.
			h, logs := newTimedHarness(t, timedOpts{dialDelay: 1500 * time.Millisecond})
			h.authorize(t)
			waitPasses(t, h, logs, 1, 1)
			h.edge.FlushPasses()

			f := fields(t, logs.with(slowPrefix)[0])
			if ms(t, f, "total_ms") != 1500 || ms(t, f, "body_ms") != 0 || ms(t, f, "conn_ms") != 1500 {
				t.Fatalf("fast-body slow-dial line: %v", f)
			}
			if counts := logs.with(countsPrefix); len(counts) != 1 || fields(t, counts[0])["added"] != `{"gt_1s":1}` {
				t.Fatalf("fast-body slow-dial counts: %v", counts)
			}
		})
	})
}

type heldFinalWriteConn struct {
	net.Conn
	holdAfter      *atomic.Bool
	delay          time.Duration
	preWroteWrites *atomic.Int32
	heldWrites     *atomic.Int32
}

func (c *heldFinalWriteConn) Write(p []byte) (int, error) {
	if c.holdAfter.Load() {
		c.heldWrites.Add(1)
		time.Sleep(c.delay)
	} else {
		c.preWroteWrites.Add(1)
	}
	return c.Conn.Write(p)
}

func TestFinalFlushHeldLandsInAddedNotPython(t *testing.T) {
	runCase := func(t *testing.T, useTLS, closeConn bool, port int, path, slowPfx, countsPfx string,
		body string, chunked bool, pythonDelay time.Duration, getCounts func(*Edge) PassCounts) {
		t.Helper()
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(port, useTLS, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				if pythonDelay > 0 {
					time.Sleep(pythonDelay)
				}
				if closeConn {
					w.Header().Set("Connection", "close")
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}

			var holdAfter atomic.Bool
			var preWroteWrites, heldWrites atomic.Int32
			tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &heldFinalWriteConn{
					Conn:           c,
					holdAfter:      &holdAfter,
					delay:          80 * time.Millisecond,
					preWroteWrites: &preWroteWrites,
					heldWrites:     &heldWrites,
				}, nil
			})
			if useTLS {
				tr.TLSClientConfig = upstream.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
			}
			t.Cleanup(tr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.passes.slow = -1
			e.settlePasses.slow = -1
			e.heartbeatPasses.slow = -1

			// Arm the conn write delay from WroteRequest so only the final
			// buffer flush after WroteRequest is held.
			e.proxy.Transport = afterTheEdge{RoundTripper: e.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{
					WroteRequest: func(httptrace.WroteRequestInfo) { holdAfter.Store(true) },
				}
			}}

			srv, edgePipe := newPipeServer(port+1, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			send := func(reqPath string) {
				holdAfter.Store(false)
				var r io.Reader = strings.NewReader(body)
				if chunked {
					r = io.NopCloser(strings.NewReader(body))
				}
				req, err := http.NewRequest(http.MethodPost, srv.URL+reqPath, r)
				if err != nil {
					t.Fatal(err)
				}
				if chunked {
					req.ContentLength = -1
				}
				req.Header.Set(TokenHeader, token)
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				respBody, _ := io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusOK {
					t.Fatalf("status = %d body = %s", resp.StatusCode, respBody)
				}
			}

			send(path)
			synctest.Wait()
			if chunked && preWroteWrites.Load() < 1 {
				t.Fatalf("expected earlier chunks to flush before WroteRequest, got %d writes", preWroteWrites.Load())
			}
			if heldWrites.Load() != 1 {
				t.Fatalf("held final flush writes = %d, want 1", heldWrites.Load())
			}

			// When keep-alive is on, also test a reused idle connection and an
			// untimed request reusing the same connection afterward.
			wantPasses := int64(1)
			if !closeConn {
				send(path)
				synctest.Wait()
				if heldWrites.Load() != 2 {
					t.Fatalf("held final flush writes after reuse = %d, want 2", heldWrites.Load())
				}
				wantPasses = 2

				// An untimed path reusing the idle connection must not perturb
				// earlier timed counts.
				holdAfter.Store(false)
				req, err := http.NewRequest(http.MethodPost, srv.URL+"/internal/gateway/other", strings.NewReader(`{}`))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(TokenHeader, token)
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				respBody, _ := io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusOK {
					t.Fatalf("status = %d body = %s", resp.StatusCode, respBody)
				}
				synctest.Wait()
			}
			e.FlushPasses()

			c := getCounts(e)
			if c.Passes != wantPasses || c.Added["le_100ms"] != wantPasses || c.Added["le_5ms"] != 0 {
				t.Fatalf("counts = %+v, want passes=%d added[le_100ms]=%d added[le_5ms]=0", c, wantPasses, wantPasses)
			}
			slowLines := logs.with(slowPfx)
			if int64(len(slowLines)) != wantPasses {
				t.Fatalf("slow lines = %d, want %d: %v", len(slowLines), wantPasses, slowLines)
			}
			wantPyMS := pythonDelay.Milliseconds()
			for i, line := range slowLines {
				f := fields(t, line)
				if ms(t, f, "write_ms") != 80 || ms(t, f, "python_ms") != wantPyMS ||
					ms(t, f, "total_ms") != 80+wantPyMS {
					t.Fatalf("pass %d slow line: %v (want write_ms=80 python_ms=%d)", i, f, wantPyMS)
				}
				if i == 1 && f["connection"] != PassConnIdle {
					t.Fatalf("pass 1 connection = %q, want idle", f["connection"])
				}
			}
			countsLines := logs.with(countsPfx)
			wantAdded := fmt.Sprintf(`{"le_100ms":%d}`, wantPasses)
			if len(countsLines) != 1 || fields(t, countsLines[0])["added"] != wantAdded {
				t.Fatalf("counts lines = %v, want added=%s", countsLines, wantAdded)
			}
		})
	}

	largeBody := `{"pad":"` + strings.Repeat("a", 5000) + `"}`
	t.Run("chunked settle held final flush", func(t *testing.T) {
		runCase(t, false, false, 10401, settlePath, settleSlowPrefix, settleCountsPrefix,
			largeBody, true, 20*time.Millisecond, (*Edge).SettlePassCounts)
	})
	t.Run("chunked heartbeat held final flush", func(t *testing.T) {
		runCase(t, false, false, 10403, heartbeatPath, heartbeatSlowPrefix, heartbeatCountsPrefix,
			largeBody, true, 20*time.Millisecond, (*Edge).HeartbeatPassCounts)
	})
	t.Run("TLS chunked authorize held final flush on new and reused conn", func(t *testing.T) {
		runCase(t, true, false, 10405, authorizePath, slowPrefix, countsPrefix,
			largeBody, true, 20*time.Millisecond, (*Edge).PassCounts)
	})
	t.Run("held final flush with immediate response and connection close", func(t *testing.T) {
		runCase(t, false, true, 10407, settlePath, settleSlowPrefix, settleCountsPrefix,
			largeBody, true, 0, (*Edge).SettlePassCounts)
	})
}

func TestUnfinishedCallerReadCountsInBodyMS(t *testing.T) {
	t.Run("streaming settle early 413 with Connection close counts pending read in body_ms", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			firstChunkSeen := make(chan struct{})
			upstream, upPipe := newPipeServer(10411, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				buf := make([]byte, 5)
				if _, err := io.ReadFull(r.Body, buf); err != nil {
					return
				}
				close(firstChunkSeen)
				time.Sleep(1500 * time.Millisecond)
				w.Header().Set("Connection", "close")
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`{"error":"too large"}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			upTr := NewTransport(upPipe.dial)
			t.Cleanup(upTr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: upTr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			handlerDone := make(chan struct{})
			srv, edgePipe := newPipeServer(10412, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(handlerDone)
				e.ServeHTTP(w, r)
			}))
			t.Cleanup(srv.Close)

			rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer rawConn.Close()

			// Send headers and the first chunk with Connection: close, then
			// leave the body unfinished while Python returns an early 413.
			reqHead := "POST " + settlePath + " HTTP/1.1\r\n" +
				"Host: edge.internal\r\n" +
				TokenHeader + ": " + token + "\r\n" +
				"Connection: close\r\n" +
				"Transfer-Encoding: chunked\r\n\r\n" +
				"5\r\n{\"a\":\r\n"
			if _, err := io.WriteString(rawConn, reqHead); err != nil {
				t.Fatal(err)
			}
			<-firstChunkSeen

			resp, err := http.ReadResponse(bufio.NewReader(rawConn), nil)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusRequestEntityTooLarge {
				t.Fatalf("status = %d, want 413", resp.StatusCode)
			}
			<-handlerDone
			synctest.Wait()

			// Close the client side so cleanup finishes cleanly after observe
			// has already recorded the pass.
			_ = rawConn.Close()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Added["le_5ms"] != 1 || c.Added["gt_1s"] != 0 || c.Status["413"] != 1 {
				t.Fatalf("settle counts with unfinished read: %+v, want le_5ms=1 gt_1s=0 status[413]=1", c)
			}
			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 {
				t.Fatalf("settle slow lines: %v", slowLines)
			}
			f := fields(t, slowLines[0])
			if f["status"] != "413" || ms(t, f, "total_ms") != 1500 || ms(t, f, "body_ms") != 1500 {
				t.Fatalf("settle slow line with unfinished read: %v", f)
			}
		})
	})

	t.Run("completed read plus unfinished read with real dial overhead", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			releaseSecond := make(chan struct{})
			unblockSecond := sync.OnceFunc(func() { close(releaseSecond) })
			defer unblockSecond()
			secondEntered := make(chan struct{})

			body := &pendingSecondReadBody{
				first:         []byte(`{"a":`),
				firstDelay:    300 * time.Millisecond,
				secondEntered: secondEntered,
				releaseSecond: releaseSecond,
			}

			upstream, upPipe := newPipeServer(10413, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				buf := make([]byte, 5)
				if _, err := io.ReadFull(r.Body, buf); err != nil {
					return
				}
				<-secondEntered
				time.Sleep(1200 * time.Millisecond)
				w.Header().Set("Connection", "close")
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`{"error":"too large"}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				time.Sleep(80 * time.Millisecond)
				return upPipe.dial(ctx, network, addr)
			})
			t.Cleanup(upTr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: upTr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, body)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)
			rec := httptest.NewRecorder()
			e.ServeHTTP(rec, req)
			if rec.Code != http.StatusRequestEntityTooLarge {
				t.Fatalf("status = %d, want 413", rec.Code)
			}

			// Verify observe counted both reads BEFORE the second read returns.
			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Added["le_100ms"] != 1 || c.Added["le_5ms"] != 0 || c.Added["gt_1s"] != 0 {
				t.Fatalf("counts while second read still blocked: %+v, want le_100ms=1", c)
			}

			unblockSecond()
			synctest.Wait()
			e.FlushPasses()

			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 {
				t.Fatalf("slow lines: %v", slowLines)
			}
			f := fields(t, slowLines[0])
			if ms(t, f, "total_ms") != 1580 || ms(t, f, "conn_ms") != 80 || ms(t, f, "body_ms") != 1500 {
				t.Fatalf("slow line: %v (want total_ms=1580 conn_ms=80 body_ms=1500)", f)
			}
		})
	})
}

type pendingSecondReadBody struct {
	first         []byte
	firstDelay    time.Duration
	reads         int
	secondEntered chan struct{}
	releaseSecond <-chan struct{}
}

func (b *pendingSecondReadBody) Read(p []byte) (int, error) {
	b.reads++
	if b.reads == 1 {
		time.Sleep(b.firstDelay)
		return copy(p, b.first), nil
	}
	if b.reads == 2 {
		close(b.secondEntered)
		<-b.releaseSecond
	}
	return 0, io.EOF
}

func (b *pendingSecondReadBody) Close() error { return nil }

func TestBlockedTotalsWriteDoesNotDelayOtherTimersSnapshots(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		var clockMu sync.Mutex
		created := time.Date(2026, 12, 22, 10, 58, 30, 0, time.UTC)
		beforeBoundary := time.Date(2026, 12, 22, 10, 59, 30, 0, time.UTC)
		afterBoundary := time.Date(2026, 12, 22, 11, 0, 10, 0, time.UTC)
		atShutdown := time.Date(2026, 12, 22, 11, 0, 20, 0, time.UTC)
		now := created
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

		var blockAuthWrite atomic.Bool
		inAuthWrite := make(chan struct{})
		var enterOnce sync.Once
		releaseAuthWrite := make(chan struct{})
		unblock := sync.OnceFunc(func() { close(releaseAuthWrite) })
		defer unblock()

		logs := &logLines{}
		logf := func(format string, args ...any) {
			line := fmt.Sprintf(format, args...)
			if blockAuthWrite.Load() && strings.HasPrefix(line, totalPrefix) && strings.Contains(line, " last=0 ") {
				enterOnce.Do(func() {
					close(inAuthWrite)
					<-releaseAuthWrite
				})
			}
			logs.logf("%s", line)
		}

		upstream, err := url.Parse("http://python.internal")
		if err != nil {
			t.Fatal(err)
		}
		e, err := New(Config{
			Token:       token,
			Upstream:    upstream,
			Boots:       &boots{},
			Clock:       getClock,
			Logf:        logf,
			ShadowEvery: time.Minute,
		})
		if err != nil {
			t.Fatal(err)
		}
		e.passes.slow = time.Hour
		e.settlePasses.slow = time.Hour
		e.heartbeatPasses.slow = time.Hour

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			e.Run(runCtx)
			close(runDone)
		}()
		defer func() {
			unblock()
			cancelRun()
			<-runDone
			e.FlushPasses()
		}()

		// Let the start lines finish before observing passes and arming the block
		// on the 10:59:30 minute tick.
		synctest.Wait()
		wantCreated := strconv.FormatInt(created.UnixMilli(), 10)
		for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
			got := logs.with(prefix)
			if len(got) != 1 || fields(t, got[0])["at_ms"] != wantCreated || !strings.Contains(got[0], `"passes":0`) {
				t.Fatalf("%q start line: %v", prefix, got)
			}
		}

		// One settle and one heartbeat finish before the 10:59:30 tick.
		sp1 := idlePass(time.Now())
		sp1.status = http.StatusOK
		e.settlePasses.observe(sp1, time.Now(), false)
		hp1 := idlePass(time.Now())
		hp1.status = http.StatusOK
		e.heartbeatPasses.observe(hp1, time.Now(), false)

		blockAuthWrite.Store(true)
		setClock(beforeBoundary)
		time.Sleep(time.Minute)
		<-inAuthWrite

		// While the authorize totals write is blocked across the 11:00:00
		// boundary, advance the clock and complete a second settle and
		// heartbeat. Both observes must not block, and neither may leak into
		// the 10:59:30 snapshots.
		setClock(afterBoundary)
		atNoCost(t, "observe settle and heartbeat while authorize totals write is blocked", func() {
			sp2 := idlePass(time.Now())
			sp2.status = http.StatusOK
			e.settlePasses.observe(sp2, time.Now(), false)
			hp2 := idlePass(time.Now())
			hp2.status = http.StatusOK
			e.heartbeatPasses.observe(hp2, time.Now(), false)
		})

		unblock()
		synctest.Wait()

		wantBefore := strconv.FormatInt(beforeBoundary.UnixMilli(), 10)
		for _, tc := range []struct {
			prefix string
			passes string
		}{
			{totalPrefix, `"passes":0`},
			{settleTotalPrefix, `"passes":1`},
			{heartbeatTotalPrefix, `"passes":1`},
		} {
			got := logs.with(tc.prefix)
			if len(got) != 2 {
				t.Fatalf("%q lines = %v, want 2", tc.prefix, got)
			}
			f := fields(t, got[1])
			if f["started_ms"] != wantCreated || f["at_ms"] != wantBefore || !strings.Contains(got[1], tc.passes) {
				t.Fatalf("%q snapshot after blocked authorize write:\n got: %s\nwant started_ms=%s at_ms=%s %s",
					tc.prefix, got[1], wantCreated, wantBefore, tc.passes)
			}
		}

		cancelRun()
		<-runDone
		setClock(atShutdown)
		e.FlushPasses()

		wantShutdown := strconv.FormatInt(atShutdown.UnixMilli(), 10)
		for _, tc := range []struct {
			prefix string
			passes string
		}{
			{settleTotalPrefix, `"passes":2`},
			{heartbeatTotalPrefix, `"passes":2`},
		} {
			got := logs.with(tc.prefix)
			if len(got) != 3 || fields(t, got[2])["at_ms"] != wantShutdown ||
				!strings.Contains(got[2], " last=1 ") || !strings.Contains(got[2], tc.passes) {
				t.Fatalf("%q shutdown line: %v", tc.prefix, got)
			}
		}
	})
}

type selectiveBlockWriter struct {
	mu              sync.Mutex
	lines           []string
	timingEntered   chan struct{}
	timingOnce      sync.Once
	unsolicitedSeen chan struct{}
	unsolicitedOnce sync.Once
	release         <-chan struct{}
}

func (w *selectiveBlockWriter) Write(p []byte) (int, error) {
	line := string(p)
	if strings.Contains(line, slowPrefix) {
		w.timingOnce.Do(func() {
			close(w.timingEntered)
			<-w.release
		})
	}
	w.mu.Lock()
	w.lines = append(w.lines, line)
	w.mu.Unlock()
	if strings.Contains(line, "Unsolicited response received on idle HTTP channel") {
		w.unsolicitedOnce.Do(func() { close(w.unsolicitedSeen) })
	}
	return len(p), nil
}

func (w *selectiveBlockWriter) all() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return strings.Join(w.lines, "")
}

// TestBlockedDefaultTimingWriteDoesNotBlockNetHTTPStandardLogger checks that
// the default timing logger is not Go's standard logger: a timing line held
// in its writer holds only the timing logger's own lock, so net/http's own
// log line, through the standard logger, still goes. Its writer lets other
// lines through while a timing line is held, which standard error does not:
// that a full standard error holds every writer is the runbook's.
func TestBlockedDefaultTimingWriteDoesNotBlockNetHTTPStandardLogger(t *testing.T) {
	// In a bubble, so the transports' own waits (the 50 ms for a request's
	// write to report done before its connection is reused) and the hang
	// guards below are on the bubble's clock.
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		unblock := sync.OnceFunc(func() { close(release) })

		sw := &selectiveBlockWriter{
			timingEntered:   make(chan struct{}),
			unsolicitedSeen: make(chan struct{}),
			release:         release,
		}
		origOut := log.Writer()
		t.Cleanup(func() { log.SetOutput(origOut) })
		log.SetOutput(sw)

		upPipe := newPipeListener(10421)
		sendExtra := make(chan struct{})
		closeExtra := sync.OnceFunc(func() { close(sendExtra) })
		var reqCount atomic.Int32
		var srvWG sync.WaitGroup
		srvWG.Add(1)
		go func() {
			defer srvWG.Done()
			for {
				conn, err := upPipe.Accept()
				if err != nil {
					return
				}
				srvWG.Add(1)
				go func(c net.Conn) {
					defer srvWG.Done()
					defer c.Close()
					br := bufio.NewReader(c)
					for {
						req, err := http.ReadRequest(br)
						if err != nil {
							return
						}
						_, _ = io.ReadAll(req.Body)
						_ = req.Body.Close()
						n := reqCount.Add(1)
						if _, err := io.WriteString(c, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"); err != nil {
							return
						}
						if n == 2 {
							<-sendExtra
							// Send unsolicited bytes after the declared response
							// length so net/http's readLoop logs via the standard
							// logger while holding pc.mu.
							_, _ = io.WriteString(c, "EXTRA\r\n")
							return
						}
					}
				}(conn)
			}
		}()

		target, err := url.Parse("http://" + upPipe.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		upTr := NewTransport(upPipe.dial)

		// Logf is nil, so New gives pass timing its own logger rather than the
		// standard logger.
		e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Transport: upTr})
		if err != nil {
			t.Fatal(err)
		}
		e.passes.slow = -1

		edgeSrv, edgePipe := newPipeServer(10422, false, nil, e)
		clientTr := &http.Transport{DisableKeepAlives: true, DisableCompression: true, DialContext: edgePipe.dial}
		client := &http.Client{Timeout: 10 * time.Second, Transport: clientTr}

		t.Cleanup(func() {
			closeExtra()
			unblock()
			clientTr.CloseIdleConnections()
			edgeSrv.Close()
			upTr.CloseIdleConnections()
			_ = upPipe.Close()
			srvWG.Wait()
			e.FlushPasses()
		})

		send := func() error {
			req, err := http.NewRequest(http.MethodPost, edgeSrv.URL+authorizePath, strings.NewReader(authorizeBody))
			if err != nil {
				return err
			}
			req.Header.Set(TokenHeader, token)
			resp, err := client.Do(req)
			if err != nil {
				return err
			}
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				return fmt.Errorf("status = %d, want 200", resp.StatusCode)
			}
			return nil
		}

		// Pass 1 triggers a slow timing write that blocks inside sw.Write,
		// holding the timing logger's lock.
		if err := send(); err != nil {
			t.Fatal(err)
		}
		select {
		case <-sw.timingEntered:
		case <-time.After(10 * time.Second):
			t.Fatal("default timing writer did not enter blocked write")
		}

		// Pass 2 reuses the keep-alive connection and returns it to the idle pool.
		if err := send(); err != nil {
			t.Fatal(err)
		}
		closeExtra()

		// net/http must log the unsolicited bytes through the standard logger
		// without blocking on the held timing logger, and Pass 3 must complete
		// while the timing write is still blocked.
		select {
		case <-sw.unsolicitedSeen:
		case <-time.After(10 * time.Second):
			t.Fatal("net/http unsolicited response log blocked on standard logger while timing write was held")
		}

		req3Done := make(chan error, 1)
		go func() { req3Done <- send() }()
		select {
		case err := <-req3Done:
			if err != nil {
				t.Fatalf("request 3 failed: %v", err)
			}
		case <-time.After(10 * time.Second):
			t.Fatal("request 3 blocked on idle pool while timing write was held")
		}

		unblock()
		e.FlushPasses()
		all := sw.all()
		if !strings.Contains(all, slowPrefix) {
			t.Fatalf("missing timing line in output: %s", all)
		}
		if !strings.Contains(all, "Unsolicited response received on idle HTTP channel") {
			t.Fatalf("missing unsolicited response line in output: %s", all)
		}
	})
}

type writeCountConn struct {
	net.Conn
	armed   *atomic.Bool
	writes  *atomic.Int32
	onClose func()
}

func (c *writeCountConn) Write(p []byte) (int, error) {
	if c.armed.Load() {
		c.writes.Add(1)
	}
	return c.Conn.Write(p)
}

func (c *writeCountConn) Close() error {
	err := c.Conn.Close()
	if c.onClose != nil {
		c.onClose()
	}
	return err
}

func TestTLSShutdownOnCancelDoesNotAdvanceWrite(t *testing.T) {
	for _, tc := range []struct {
		name       string
		port       int
		reuse      bool
		dialDelay  time.Duration
		wantConn   string
		wantTotal  int64
		wantConnMS int64
	}{
		{"new TLS connection", 10431, false, 2 * time.Millisecond, PassConnNew, 1502, 2},
		{"reused idle TLS connection", 10433, true, 0, PassConnIdle, 1500, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				var holdReq atomic.Bool
				gotReq := make(chan struct{})
				var gotOnce sync.Once
				releaseUpstream := make(chan struct{})
				unblockUpstream := sync.OnceFunc(func() { close(releaseUpstream) })
				defer unblockUpstream()

				upstream, upPipe := newPipeServer(tc.port, true, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					if !holdReq.Load() {
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(`{"ok":true}`))
						return
					}
					gotOnce.Do(func() { close(gotReq) })
					select {
					case <-r.Context().Done():
					case <-releaseUpstream:
					}
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}

				var afterCancel atomic.Bool
				var writesAfterCancel atomic.Int32
				upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if tc.dialDelay > 0 {
						time.Sleep(tc.dialDelay)
					}
					c, err := upPipe.dial(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					return &writeCountConn{Conn: c, armed: &afterCancel, writes: &writesAfterCancel}, nil
				})
				upTr.TLSClientConfig = upstream.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
				t.Cleanup(upTr.CloseIdleConnections)

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Transport: upTr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)

				srv, edgePipe := newPipeServer(tc.port+1, false, nil, e)
				t.Cleanup(srv.Close)
				clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
				t.Cleanup(clientTr.CloseIdleConnections)
				client := &http.Client{Transport: clientTr}

				wantPasses := int64(1)
				if tc.reuse {
					req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{"warm":1}`))
					if err != nil {
						t.Fatal(err)
					}
					req.Header.Set(TokenHeader, token)
					resp, err := client.Do(req)
					if err != nil {
						t.Fatal(err)
					}
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					synctest.Wait()
					wantPasses = 2
				}

				holdReq.Store(true)
				reqCtx, cancel := context.WithCancel(context.Background())
				req, err := http.NewRequestWithContext(reqCtx, http.MethodPost, srv.URL+settlePath,
					strings.NewReader(`{"settle":1}`))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(TokenHeader, token)

				errCh := make(chan error, 1)
				go func() {
					resp, err := client.Do(req)
					if err == nil {
						_, _ = io.ReadAll(resp.Body)
						_ = resp.Body.Close()
					}
					errCh <- err
				}()

				<-gotReq
				synctest.Wait()
				time.Sleep(1500 * time.Millisecond)

				afterCancel.Store(true)
				cancel()
				if err := <-errCh; err == nil {
					t.Fatal("expected canceled settle request to return an error")
				}
				synctest.Wait()
				unblockUpstream()
				e.FlushPasses()

				if writesAfterCancel.Load() == 0 {
					t.Fatal("expected TLS close_notify write after cancel")
				}
				c := e.SettlePassCounts()
				if c.Passes != wantPasses || c.Added["le_5ms"] != wantPasses ||
					c.Added["gt_1s"] != 0 || c.Status["none"] != 1 {
					t.Fatalf("settle counts after TLS cancel: %+v, want passes=%d le_5ms=%d gt_1s=0 status[none]=1",
						c, wantPasses, wantPasses)
				}
				slowLines := logs.with(settleSlowPrefix)
				if len(slowLines) != 1 {
					t.Fatalf("settle slow lines: %v", slowLines)
				}
				f := fields(t, slowLines[0])
				if f["status"] != "unreached" || f["connection"] != tc.wantConn ||
					ms(t, f, "total_ms") != tc.wantTotal || ms(t, f, "conn_ms") != tc.wantConnMS ||
					ms(t, f, "write_ms") != 0 || ms(t, f, "python_ms") != 1500 {
					t.Fatalf("settle slow line after TLS cancel: %v", f)
				}
			})
		})
	}
}

type signalHeldWriteConn struct {
	net.Conn
	holdAfter *atomic.Bool
	delay     time.Duration
	onHold    func()
	held      *atomic.Int32
}

func (c *signalHeldWriteConn) Write(p []byte) (int, error) {
	if c.holdAfter.Load() {
		c.held.Add(1)
		if c.onHold != nil {
			c.onHold()
		}
		time.Sleep(c.delay)
	}
	return c.Conn.Write(p)
}

func TestFinalFlushHeldDuringSplit1xxLandsInAddedNotPython(t *testing.T) {
	t.Run("split 103 Early Hints around final flush", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upPipe := newPipeListener(10435)
			t.Cleanup(func() { _ = upPipe.Close() })

			finalWriteStarted := make(chan struct{})
			markFinalWrite := sync.OnceFunc(func() { close(finalWriteStarted) })
			upDone := make(chan error, 1)
			go func() {
				conn, err := upPipe.Accept()
				if err != nil {
					upDone <- err
					return
				}
				defer conn.Close()
				br := bufio.NewReader(conn)
				req, err := http.ReadRequest(br)
				if err != nil {
					upDone <- err
					return
				}
				// Read the first chunk before the caller closes the request body.
				buf := make([]byte, 5000)
				if _, err := io.ReadFull(req.Body, buf); err != nil {
					upDone <- err
					return
				}
				// Begin a 103 Early Hints response so GotFirstResponseByte fires
				// before the final chunk flush starts.
				if _, err := io.WriteString(conn, "HTTP/1.1 103 Early Hints\r\n"); err != nil {
					upDone <- err
					return
				}
				// Finish the 103 while the 80 ms final flush is in flight.
				<-finalWriteStarted
				time.Sleep(10 * time.Millisecond)
				if _, err := io.WriteString(conn, "Link: </x>; rel=preload\r\n\r\n"); err != nil {
					upDone <- err
					return
				}
				if _, err := io.ReadAll(req.Body); err != nil {
					upDone <- err
					return
				}
				time.Sleep(20 * time.Millisecond)
				_, err = io.WriteString(conn, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
				upDone <- err
			}()

			target, err := url.Parse("http://" + upPipe.Addr().String())
			if err != nil {
				t.Fatal(err)
			}

			var holdFinal atomic.Bool
			var heldWrites atomic.Int32
			upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				time.Sleep(2 * time.Millisecond)
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &signalHeldWriteConn{
					Conn:      c,
					holdAfter: &holdFinal,
					delay:     80 * time.Millisecond,
					onHold:    markFinalWrite,
					held:      &heldWrites,
				}, nil
			})
			t.Cleanup(upTr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: upTr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			gotFirstByte := make(chan struct{})
			markFirstByte := sync.OnceFunc(func() { close(gotFirstByte) })
			e.proxy.Transport = afterTheEdge{RoundTripper: e.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{
					GotFirstResponseByte: markFirstByte,
					WroteRequest:         func(httptrace.WroteRequestInfo) { holdFinal.Store(true) },
				}
			}}

			srv, edgePipe := newPipeServer(10436, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			pr, pw := io.Pipe()
			go func() {
				_, _ = pw.Write([]byte(`{"pad":"` + strings.Repeat("a", 4990) + `"}`))
				<-gotFirstByte
				_ = pw.Close()
			}()

			var hints atomic.Int32
			ctx := httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
				Got1xxResponse: func(code int, _ textproto.MIMEHeader) error {
					if code == http.StatusEarlyHints {
						hints.Add(1)
					}
					return nil
				},
			})
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, srv.URL+settlePath, pr)
			if err != nil {
				t.Fatal(err)
			}
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)

			resp, err := client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			body, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err := <-upDone; err != nil {
				t.Fatalf("upstream error: %v", err)
			}
			if resp.StatusCode != http.StatusOK || string(body) != `{"ok":true}` || hints.Load() != 1 {
				t.Fatalf("response: status=%d body=%q hints=%d", resp.StatusCode, body, hints.Load())
			}
			synctest.Wait()
			e.FlushPasses()

			if heldWrites.Load() != 1 {
				t.Fatalf("held final writes = %d, want 1", heldWrites.Load())
			}
			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Added["le_100ms"] != 1 || c.Added["le_5ms"] != 0 {
				t.Fatalf("settle counts during split 103: %+v, want le_100ms=1 le_5ms=0", c)
			}
			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 {
				t.Fatalf("settle slow lines: %v", slowLines)
			}
			f := fields(t, slowLines[0])
			if ms(t, f, "conn_ms") != 2 || ms(t, f, "write_ms") != 80 ||
				ms(t, f, "python_ms") != 20 || ms(t, f, "response_ms") != 0 || ms(t, f, "total_ms") != 102 {
				t.Fatalf("settle slow line during split 103: %v", f)
			}
		})
	})

	t.Run("zero-length response reused by untimed request keeps connection unbound", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			req2BodyRead := make(chan struct{})
			markReq2BodyRead := sync.OnceFunc(func() { close(req2BodyRead) })
			upstream, upPipe := newPipeServer(10437, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				if r.URL.Path == settlePath {
					time.Sleep(200 * time.Millisecond)
					w.WriteHeader(http.StatusNoContent)
					return
				}
				markReq2BodyRead()
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			var holdWrite atomic.Bool
			var held atomic.Int32
			upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &signalHeldWriteConn{Conn: c, holdAfter: &holdWrite, delay: 80 * time.Millisecond, held: &held}, nil
			})
			t.Cleanup(upTr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: upTr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			pooled := make(chan struct{})
			markPooled := sync.OnceFunc(func() { close(pooled) })
			releasePutIdle := make(chan struct{})
			unblockPutIdle := sync.OnceFunc(func() { close(releasePutIdle) })
			defer unblockPutIdle()

			var mu sync.Mutex
			var req1Conn, req2Conn net.Conn
			var req2Reused, req2WasIdle bool

			tr := e.proxy.Transport.(tracedTransport)
			origBase := tr.base
			tr.base = roundTripFunc(func(r *http.Request) (*http.Response, error) {
				var trace *httptrace.ClientTrace
				if r.URL.Path == settlePath {
					trace = &httptrace.ClientTrace{
						GotConn: func(info httptrace.GotConnInfo) {
							mu.Lock()
							req1Conn = info.Conn
							mu.Unlock()
						},
						// Pause right after http.Transport inserts the conn into the
						// idle pool and before tracedTransport unbinds or marks headers.
						PutIdleConn: func(err error) {
							if err != nil {
								return
							}
							markPooled()
							<-releasePutIdle
						},
					}
				} else {
					trace = &httptrace.ClientTrace{
						GotConn: func(info httptrace.GotConnInfo) {
							mu.Lock()
							req2Conn = info.Conn
							req2Reused = info.Reused
							req2WasIdle = info.WasIdle
							mu.Unlock()
						},
					}
				}
				return origBase.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), trace)))
			})
			e.proxy.Transport = tr

			srv, edgePipe := newPipeServer(10438, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			req1Err := make(chan error, 1)
			go func() {
				req1, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{"a":1}`))
				if err != nil {
					req1Err <- err
					return
				}
				req1.Header.Set(TokenHeader, token)
				resp1, err := client.Do(req1)
				if err != nil {
					req1Err <- err
					return
				}
				_, _ = io.ReadAll(resp1.Body)
				_ = resp1.Body.Close()
				if resp1.StatusCode != http.StatusNoContent {
					req1Err <- fmt.Errorf("req1 status = %d, want 204", resp1.StatusCode)
					return
				}
				req1Err <- nil
			}()

			<-pooled

			// Reuse the idle connection on an untimed request with a slow write
			// before the first pass records final headers.
			holdWrite.Store(true)
			req2Err := make(chan error, 1)
			go func() {
				req2, err := http.NewRequest(http.MethodPost, srv.URL+"/internal/gateway/other", strings.NewReader(`{}`))
				if err != nil {
					req2Err <- err
					return
				}
				req2.Header.Set(TokenHeader, token)
				resp2, err := client.Do(req2)
				if err != nil {
					req2Err <- err
					return
				}
				_, _ = io.ReadAll(resp2.Body)
				_ = resp2.Body.Close()
				if resp2.StatusCode != http.StatusOK {
					req2Err <- fmt.Errorf("req2 status = %d, want 200", resp2.StatusCode)
					return
				}
				req2Err <- nil
			}()

			<-req2BodyRead
			synctest.Wait()
			unblockPutIdle()

			if err := <-req1Err; err != nil {
				t.Fatal(err)
			}
			if err := <-req2Err; err != nil {
				t.Fatal(err)
			}

			synctest.Wait()
			e.FlushPasses()

			mu.Lock()
			c1, c2, reused, wasIdle := req1Conn, req2Conn, req2Reused, req2WasIdle
			mu.Unlock()
			if c1 == nil || c2 != c1 || !reused || !wasIdle {
				t.Fatalf("untimed request did not reuse the 204 idle conn: c1=%p c2=%p reused=%v wasIdle=%v",
					c1, c2, reused, wasIdle)
			}
			if held.Load() == 0 {
				t.Fatalf("expected held writes on reused conn, got 0")
			}

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Added["le_5ms"] != 1 || c.Status["204"] != 1 {
				t.Fatalf("settle counts after 204 and untimed reuse: %+v", c)
			}
			f := fields(t, logs.with(settleSlowPrefix)[0])
			wantPython := 200 + int64(held.Load())*80
			if ms(t, f, "python_ms") != wantPython || ms(t, f, "write_ms") != 0 {
				t.Fatalf("settle slow line after 204: %v (want python_ms=%d write_ms=0)", f, wantPython)
			}
		})
	})
}

type holdWriteConn struct {
	net.Conn
	limit   int64
	mu      sync.Mutex
	written int64
	release <-chan struct{}
	entered func()
	onDone  func()
	err     error
}

func (c *holdWriteConn) Write(p []byte) (int, error) {
	c.mu.Lock()
	rem := c.limit - c.written
	c.mu.Unlock()
	if rem > 0 {
		chunk := p
		if int64(len(chunk)) > rem {
			chunk = p[:rem]
		}
		n, err := c.Conn.Write(chunk)
		c.mu.Lock()
		c.written += int64(n)
		c.mu.Unlock()
		if err != nil || n < len(chunk) || len(chunk) == len(p) {
			return n, err
		}
		if c.entered != nil {
			c.entered()
		}
		<-c.release
		if c.onDone != nil {
			c.onDone()
		}
		return n, c.err
	}
	if c.entered != nil {
		c.entered()
	}
	<-c.release
	if c.onDone != nil {
		c.onDone()
	}
	return 0, c.err
}

type signalResponseWriter struct {
	*httptest.ResponseRecorder
	onWrite func()
}

func (w *signalResponseWriter) Write(p []byte) (int, error) {
	n, err := w.ResponseRecorder.Write(p)
	if w.onWrite != nil {
		w.onWrite()
	}
	return n, err
}

func TestPendingReadEndingAfterPassEndCountsOnlyUpToDone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		secondEntered := make(chan struct{})
		releaseSecond := make(chan struct{})
		unblockSecond := sync.OnceFunc(func() { close(releaseSecond) })
		defer unblockSecond()

		body := &pendingSecondReadBody{
			first:         []byte(`{"a":`),
			secondEntered: secondEntered,
			releaseSecond: releaseSecond,
		}

		upstream, upPipe := newPipeServer(10445, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			buf := make([]byte, 5)
			if _, err := io.ReadFull(r.Body, buf); err != nil {
				return
			}
			<-secondEntered
			time.Sleep(100 * time.Millisecond)
			w.Header().Set("Connection", "close")
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", "21")
			w.WriteHeader(http.StatusRequestEntityTooLarge)
			_, _ = w.Write([]byte(`{"error":"too large"}`))
		}))
		t.Cleanup(upstream.Close)
		target, err := url.Parse(upstream.URL)
		if err != nil {
			t.Fatal(err)
		}
		upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
			time.Sleep(26 * time.Millisecond)
			return upPipe.dial(ctx, network, addr)
		})
		t.Cleanup(upTr.CloseIdleConnections)

		logs := &logLines{}
		e, err := New(Config{
			Token:     token,
			Upstream:  target,
			Boots:     &boots{},
			Transport: upTr,
			Logf:      logs.logf,
		})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		e.settlePasses.slow = -1

		var captured atomic.Pointer[passTrace]
		baseTr := e.proxy.Transport
		e.proxy.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if p, ok := r.Context().Value(passKey{}).(*passTrace); ok {
				captured.Store(p)
			}
			return baseTr.RoundTrip(r)
		})

		var responseWritten atomic.Bool
		var doneIntercepted atomic.Bool
		var sampledDone time.Time
		e.settlePasses.clock = func() time.Time {
			if responseWritten.Load() && doneIntercepted.CompareAndSwap(false, true) {
				p := captured.Load()
				if p != nil && p.mu.TryLock() {
					// Without holding pass.mu when sampling done, let the
					// pending read complete 2 ms after done before phases()
					// acquires the lock.
					p.mu.Unlock()
					tDone := time.Now()
					sampledDone = tDone
					time.Sleep(2 * time.Millisecond)
					unblockSecond()
					synctest.Wait()
					return tDone
				}
				sampledDone = time.Now()
				return sampledDone
			}
			return time.Now()
		}

		req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, body)
		req.ContentLength = -1
		req.Header.Set(TokenHeader, token)
		rec := httptest.NewRecorder()
		sw := &signalResponseWriter{
			ResponseRecorder: rec,
			onWrite:          func() { responseWritten.Store(true) },
		}
		e.ServeHTTP(sw, req)
		if rec.Code != http.StatusRequestEntityTooLarge {
			t.Fatalf("status = %d, want 413", rec.Code)
		}

		// Complete the pending read 2 ms after done; it may only count up to done.
		time.Sleep(2 * time.Millisecond)
		unblockSecond()
		synctest.Wait()
		e.FlushPasses()

		c := e.SettlePassCounts()
		if c.Passes != 1 || c.Added["le_50ms"] != 1 || c.Added["le_25ms"] != 0 {
			t.Fatalf("settle counts after post-done read completion: %+v, want le_50ms=1 le_25ms=0", c)
		}
		slowLines := logs.with(settleSlowPrefix)
		if len(slowLines) != 1 {
			t.Fatalf("settle slow lines: %v", slowLines)
		}
		f := fields(t, slowLines[0])
		if ms(t, f, "total_ms") != 126 || ms(t, f, "conn_ms") != 26 || ms(t, f, "body_ms") != 100 {
			t.Fatalf("settle slow line after post-done read: %v (want total_ms=126 conn_ms=26 body_ms=100)", f)
		}
		if p := captured.Load(); p == nil {
			t.Fatal("pass trace was not captured")
		} else if s := p.phases(sampledDone); s.body != 100*time.Millisecond {
			t.Fatalf("post-read phases(done).body = %v, want 100ms", s.body)
		}
	})
}

func TestTLSCloseNotifyOnServerCloseDoesNotAdvanceWrite(t *testing.T) {
	for _, tc := range []struct {
		name           string
		port           int
		reuse          bool
		status204      bool
		dialDelay      time.Duration
		wantConn       string
		wantTotal      int64
		wantConnMS     int64
		wantStatus     string
		wantStatusKey  string
		wantHTTPStatus int
	}{
		{
			name:           "closes without headers on new TLS connection",
			port:           10451,
			reuse:          false,
			status204:      false,
			dialDelay:      2 * time.Millisecond,
			wantConn:       PassConnNew,
			wantTotal:      1502,
			wantConnMS:     2,
			wantStatus:     "unreached",
			wantStatusKey:  "none",
			wantHTTPStatus: http.StatusBadGateway,
		},
		{
			name:           "closes without headers on reused idle TLS connection",
			port:           10453,
			reuse:          true,
			status204:      false,
			dialDelay:      0,
			wantConn:       PassConnIdle,
			wantTotal:      1500,
			wantConnMS:     0,
			wantStatus:     "unreached",
			wantStatusKey:  "none",
			wantHTTPStatus: http.StatusBadGateway,
		},
		{
			name:           "Connection close 204 on new TLS connection",
			port:           10455,
			reuse:          false,
			status204:      true,
			dialDelay:      2 * time.Millisecond,
			wantConn:       PassConnNew,
			wantTotal:      1502,
			wantConnMS:     2,
			wantStatus:     "204",
			wantStatusKey:  "204",
			wantHTTPStatus: http.StatusNoContent,
		},
		{
			name:           "Connection close 204 on reused idle TLS connection",
			port:           10457,
			reuse:          true,
			status204:      true,
			dialDelay:      0,
			wantConn:       PassConnIdle,
			wantTotal:      1500,
			wantConnMS:     0,
			wantStatus:     "204",
			wantStatusKey:  "204",
			wantHTTPStatus: http.StatusNoContent,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				var holdReq atomic.Bool
				var afterWait atomic.Bool
				var writesAfterWait atomic.Int32
				connClosed := make(chan struct{})
				markConnClosed := sync.OnceFunc(func() { close(connClosed) })

				upstream, upPipe := newPipeServer(tc.port, true, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					if !holdReq.Load() {
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(`{"ok":true}`))
						return
					}
					time.Sleep(1500 * time.Millisecond)
					afterWait.Store(true)
					hj, ok := w.(http.Hijacker)
					if !ok {
						return
					}
					conn, rw, err := hj.Hijack()
					if err != nil {
						return
					}
					if !tc.status204 {
						_ = conn.Close()
						return
					}
					// Flush the 204 Connection: close headers, then drain until EOF
					// so the client's TLS close_notify completes on net.Pipe without
					// stalling on TLS's close_notify write deadline.
					_, _ = io.WriteString(rw, "HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
					_ = rw.Flush()
					_, _ = io.Copy(io.Discard, conn)
					_ = conn.Close()
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}

				upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if tc.dialDelay > 0 {
						time.Sleep(tc.dialDelay)
					}
					c, err := upPipe.dial(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					return &writeCountConn{
						Conn:   c,
						armed:  &afterWait,
						writes: &writesAfterWait,
						onClose: func() {
							if afterWait.Load() {
								markConnClosed()
							}
						},
					}, nil
				})
				upTr.TLSClientConfig = upstream.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
				t.Cleanup(upTr.CloseIdleConnections)

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Transport: upTr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)

				if tc.status204 {
					tr := e.proxy.Transport.(tracedTransport)
					origBase := tr.base
					tr.base = roundTripFunc(func(r *http.Request) (*http.Response, error) {
						resp, err := origBase.RoundTrip(r)
						if holdReq.Load() {
							// Wait for readLoop to finish closing the connection and writing
							// TLS close_notify before tracedTransport records final headers.
							<-connClosed
						}
						return resp, err
					})
					e.proxy.Transport = tr
				}

				srv, edgePipe := newPipeServer(tc.port+1, false, nil, e)
				t.Cleanup(srv.Close)
				clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
				t.Cleanup(clientTr.CloseIdleConnections)
				client := &http.Client{Transport: clientTr}

				wantPasses := int64(1)
				if tc.reuse {
					req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{"warm":1}`))
					if err != nil {
						t.Fatal(err)
					}
					req.Header.Set(TokenHeader, token)
					resp, err := client.Do(req)
					if err != nil {
						t.Fatal(err)
					}
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					synctest.Wait()
					wantPasses = 2
				}

				holdReq.Store(true)
				req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{"settle":1}`))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(TokenHeader, token)
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != tc.wantHTTPStatus {
					t.Fatalf("status = %d, want %d", resp.StatusCode, tc.wantHTTPStatus)
				}
				synctest.Wait()
				e.FlushPasses()

				if writesAfterWait.Load() == 0 {
					t.Fatal("expected TLS close_notify write after upstream wait")
				}
				c := e.SettlePassCounts()
				if c.Passes != wantPasses || c.Added["le_5ms"] != wantPasses ||
					c.Added["gt_1s"] != 0 || c.Status[tc.wantStatusKey] != 1 {
					t.Fatalf("settle counts after TLS server close: %+v, want passes=%d le_5ms=%d gt_1s=0 status[%s]=1",
						c, wantPasses, wantPasses, tc.wantStatusKey)
				}
				slowLines := logs.with(settleSlowPrefix)
				if len(slowLines) != 1 {
					t.Fatalf("settle slow lines: %v", slowLines)
				}
				f := fields(t, slowLines[0])
				if f["status"] != tc.wantStatus || f["connection"] != tc.wantConn ||
					ms(t, f, "total_ms") != tc.wantTotal || ms(t, f, "conn_ms") != tc.wantConnMS ||
					ms(t, f, "write_ms") != 0 || ms(t, f, "python_ms") != 1500 {
					t.Fatalf("settle slow line after TLS server close: %v", f)
				}
			})
		})
	}
}

func TestDialTLSContextSettingsAndHooks(t *testing.T) {
	t.Run("ConnectionState reachable on TLS conn and absent on plain HTTP", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			tlsSrv, tlsPipe := newPipeServer(10461, true, nil, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusNoContent)
			}))
			t.Cleanup(tlsSrv.Close)
			tlsTr := NewTransport(tlsPipe.dial)
			tlsTr.TLSClientConfig = tlsSrv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
			t.Cleanup(tlsTr.CloseIdleConnections)

			var gotTLSConn net.Conn
			tlsReq, err := http.NewRequestWithContext(httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
				GotConn: func(info httptrace.GotConnInfo) { gotTLSConn = info.Conn },
			}), http.MethodGet, tlsSrv.URL, nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := tlsTr.RoundTrip(tlsReq)
			if err != nil {
				t.Fatal(err)
			}
			_ = resp.Body.Close()

			if _, isRawTLS := gotTLSConn.(*tls.Conn); isRawTLS {
				t.Fatalf("GotConn returned raw *tls.Conn; wrapper is not above TLS")
			}
			if unwrapWriteTimedConn(gotTLSConn) == nil {
				t.Fatalf("GotConn %T did not unwrap to writeTimedConn", gotTLSConn)
			}
			csConn, ok := gotTLSConn.(interface{ ConnectionState() tls.ConnectionState })
			if !ok {
				t.Fatalf("TLS conn %T does not implement ConnectionState()", gotTLSConn)
			}
			if cs := csConn.ConnectionState(); !cs.HandshakeComplete || cs.Version == 0 {
				t.Fatalf("unexpected ConnectionState: %+v", cs)
			}

			plainSrv, plainPipe := newPipeServer(10462, false, nil, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusNoContent)
			}))
			t.Cleanup(plainSrv.Close)
			plainTr := NewTransport(plainPipe.dial)
			t.Cleanup(plainTr.CloseIdleConnections)

			var gotPlainConn net.Conn
			plainReq, err := http.NewRequestWithContext(httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
				GotConn: func(info httptrace.GotConnInfo) { gotPlainConn = info.Conn },
			}), http.MethodGet, plainSrv.URL, nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err = plainTr.RoundTrip(plainReq)
			if err != nil {
				t.Fatal(err)
			}
			_ = resp.Body.Close()

			if unwrapWriteTimedConn(gotPlainConn) == nil {
				t.Fatalf("plain GotConn %T did not unwrap to writeTimedConn", gotPlainConn)
			}
			if _, ok := gotPlainConn.(interface{ ConnectionState() tls.ConnectionState }); ok {
				t.Fatalf("plain HTTP conn %T unexpectedly implements ConnectionState()", gotPlainConn)
			}
		})
	})

	t.Run("ServerName defaults from address unless set and ALPN is main's without h2", func(t *testing.T) {
		for _, tc := range []struct {
			name           string
			port           int
			noConfig       bool
			websocket      bool
			configuredName string
			wantServerName string
			wantProtos     []string
		}{
			{"defaults from address", 10463, false, false, "", "upstream.internal", []string{"http/1.1"}},
			{"preserves configured ServerName", 10464, false, false, "custom.internal", "custom.internal", []string{"http/1.1"}},
			// Production sets no TLS config: no ALPN, as main's transport.
			{"no config offers no protocols", 10465, true, false, "", "upstream.internal", nil},
			// Go's transport offers none for a WebSocket upgrade.
			{"a websocket upgrade offers no protocols", 10466, false, true, "", "upstream.internal", nil},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					type helloSeen struct {
						serverName string
						protos     []string
					}
					seenCh := make(chan helloSeen, 1)
					pl := newPipeListener(tc.port)
					srv := &httptest.Server{
						Listener: pl,
						Config: &http.Server{
							Handler:  http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }),
							ErrorLog: log.New(io.Discard, "", 0),
						},
						TLS: &tls.Config{
							GetConfigForClient: func(hello *tls.ClientHelloInfo) (*tls.Config, error) {
								select {
								case seenCh <- helloSeen{serverName: hello.ServerName, protos: slices.Clone(hello.SupportedProtos)}:
								default:
								}
								return nil, errors.New("stop after ClientHello")
							},
						},
					}
					srv.StartTLS()
					t.Cleanup(srv.Close)

					tr := NewTransport(pl.dial)
					if !tc.noConfig {
						tr.TLSClientConfig = &tls.Config{
							ServerName: tc.configuredName,
							NextProtos: []string{"h2", "http/1.1"},
						}
					}
					t.Cleanup(tr.CloseIdleConnections)

					req, err := http.NewRequest(http.MethodGet, "https://upstream.internal:8443/ping", nil)
					if err != nil {
						t.Fatal(err)
					}
					if tc.websocket {
						req.Header.Set("Connection", "keep-alive, Upgrade")
						req.Header.Set("Upgrade", "WebSocket")
					}
					resp, err := tracedTransport{base: tr}.RoundTrip(req)
					if err == nil {
						_ = resp.Body.Close()
					}
					select {
					case seen := <-seenCh:
						if seen.serverName != tc.wantServerName {
							t.Fatalf("TLS ServerName = %q, want %q", seen.serverName, tc.wantServerName)
						}
						if !slices.Equal(seen.protos, tc.wantProtos) {
							t.Fatalf("TLS NextProtos = %v, want %v", seen.protos, tc.wantProtos)
						}
					default:
						t.Fatalf("TLS server saw no ClientHello (RoundTrip err=%v)", err)
					}
				})
			})
		}
	})

	t.Run("TLSHandshakeTimeout aborts stalled handshake and records tls error", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, logs := newTimedHarness(t, timedOpts{tls: true, firstReadDelay: 200 * time.Millisecond})
			h.upstream.Config.ErrorLog = log.New(io.Discard, "", 0)
			h.edge.cfg.Transport.(*http.Transport).TLSHandshakeTimeout = 50 * time.Millisecond
			h.edge.passes.slow = -1

			resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusBadGateway {
				t.Fatalf("status = %d, want 502", resp.StatusCode)
			}
			waitPasses(t, h, logs, 1, 1)
			f := fields(t, logs.with(slowPrefix)[0])
			if f["status"] != "unreached" || f["phase"] != PassPhaseConn ||
				ms(t, f, "tls_ms") != 50 || ms(t, f, "total_ms") != 50 || f["tls_errors"] != "1" {
				t.Fatalf("timed-out TLS handshake slow line: %v", f)
			}
		})
	})

	t.Run("default dialer fires connect and TLS trace hooks on HTTPS", func(t *testing.T) {
		srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusNoContent)
		}))
		defer srv.Close()

		tr := NewTransport(nil)
		tr.TLSClientConfig = srv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
		defer tr.CloseIdleConnections()

		var connectStart, connectDone, tlsStart, tlsDone atomic.Int32
		var tlsState tls.ConnectionState
		var tlsErr error
		var gotConn net.Conn
		ctx := httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
			ConnectStart:      func(string, string) { connectStart.Add(1) },
			ConnectDone:       func(string, string, error) { connectDone.Add(1) },
			TLSHandshakeStart: func() { tlsStart.Add(1) },
			TLSHandshakeDone: func(cs tls.ConnectionState, err error) {
				tlsState, tlsErr = cs, err
				tlsDone.Add(1)
			},
			GotConn: func(info httptrace.GotConnInfo) { gotConn = info.Conn },
		})
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, srv.URL, nil)
		if err != nil {
			t.Fatal(err)
		}
		resp, err := tr.RoundTrip(req)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()

		if connectStart.Load() != 1 || connectDone.Load() != 1 {
			t.Fatalf("connect hooks: start=%d done=%d, want 1 and 1", connectStart.Load(), connectDone.Load())
		}
		if tlsStart.Load() != 1 || tlsDone.Load() != 1 || tlsErr != nil || !tlsState.HandshakeComplete {
			t.Fatalf("TLS hooks: start=%d done=%d err=%v complete=%v",
				tlsStart.Load(), tlsDone.Load(), tlsErr, tlsState.HandshakeComplete)
		}
		csConn, ok := gotConn.(interface{ ConnectionState() tls.ConnectionState })
		if !ok || !csConn.ConnectionState().HandshakeComplete {
			t.Fatalf("GotConn %T did not expose completed ConnectionState", gotConn)
		}
		if _, isRawTLS := gotConn.(*tls.Conn); isRawTLS {
			t.Fatalf("GotConn returned raw *tls.Conn; wrapper is not above TLS")
		}
	})
}

func TestWriteTimedConnIgnoresWritesAfterCancelOrHeaders(t *testing.T) {
	t.Run("after request context is done", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c1, c2 := net.Pipe()
			_ = c2.Close()
			defer c1.Close()

			t0 := time.Now()
			reqCtx, cancel := context.WithCancel(context.Background())
			p := &passTrace{arrived: t0, forwarded: t0, gotConn: t0, wrote: t0, reqDone: reqCtx.Done()}
			wc := &writeTimedConn{Conn: c1}
			wc.bind(p, 0)

			time.Sleep(1500 * time.Millisecond)
			cancel()
			_, _ = wc.Write([]byte("late"))

			s := p.phases(time.Now())
			if s.write != 0 || s.python != 1500*time.Millisecond {
				t.Fatalf("phases after post-cancel write: write=%v python=%v, want 0 and 1.5s", s.write, s.python)
			}
		})
	})

	t.Run("after final response headers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c1, c2 := net.Pipe()
			_ = c2.Close()
			defer c1.Close()

			t0 := time.Now()
			p := &passTrace{arrived: t0, forwarded: t0, gotConn: t0, wrote: t0, reqDone: context.Background().Done()}
			wc := &writeTimedConn{Conn: c1}
			wc.bind(p, 0)

			time.Sleep(1500 * time.Millisecond)
			p.headers = time.Now()
			p.status = http.StatusOK
			_, _ = wc.Write([]byte("late"))

			s := p.phases(time.Now())
			if s.write != 0 || s.python != 1500*time.Millisecond {
				t.Fatalf("phases after post-headers write: write=%v python=%v, want 0 and 1.5s", s.write, s.python)
			}
		})
	})
}

type failWriteConn struct {
	net.Conn
	fail *atomic.Bool
}

func (c *failWriteConn) Write(p []byte) (int, error) {
	if c.fail.Load() {
		return 0, io.ErrClosedPipe
	}
	return c.Conn.Write(p)
}

func TestRetryResetsEarlierAttemptTiming(t *testing.T) {
	t.Run("empty settle failed redial lands in conn and added", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10467, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}

			var failIdleWrite atomic.Bool
			var failNextDial atomic.Bool
			upTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				if failNextDial.Load() {
					time.Sleep(1500 * time.Millisecond)
					return nil, errors.New("redial failed")
				}
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &failWriteConn{Conn: c, fail: &failIdleWrite}, nil
			})
			t.Cleanup(upTr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: upTr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			var countHooks atomic.Bool
			var getConnCalls, gotConnCalls, wroteReqCalls atomic.Int32
			tr := e.proxy.Transport.(tracedTransport)
			origBase := tr.base
			tr.base = roundTripFunc(func(r *http.Request) (*http.Response, error) {
				if !countHooks.Load() {
					return origBase.RoundTrip(r)
				}
				trace := &httptrace.ClientTrace{
					GetConn:      func(string) { getConnCalls.Add(1) },
					GotConn:      func(httptrace.GotConnInfo) { gotConnCalls.Add(1) },
					WroteRequest: func(httptrace.WroteRequestInfo) { wroteReqCalls.Add(1) },
				}
				return origBase.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), trace)))
			})
			e.proxy.Transport = tr

			srv, edgePipe := newPipeServer(10468, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			// Warm one idle upstream connection.
			warmReq, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{"warm":1}`))
			if err != nil {
				t.Fatal(err)
			}
			warmReq.Header.Set(TokenHeader, token)
			warmResp, err := client.Do(warmReq)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(warmResp.Body)
			_ = warmResp.Body.Close()
			if warmResp.StatusCode != http.StatusOK {
				t.Fatalf("warm status = %d, want 200", warmResp.StatusCode)
			}
			synctest.Wait()

			// Empty settle reuses the idle connection; its buffered header flush fails
			// with zero bytes written, so Go retries and spends 1.5 s in a failed dial.
			failIdleWrite.Store(true)
			failNextDial.Store(true)
			countHooks.Store(true)
			req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, http.NoBody)
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set(TokenHeader, token)
			resp, err := client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusBadGateway {
				t.Fatalf("status = %d, want 502", resp.StatusCode)
			}
			synctest.Wait()
			e.FlushPasses()

			if getConnCalls.Load() != 2 || gotConnCalls.Load() != 1 || wroteReqCalls.Load() != 1 {
				t.Fatalf("expected retry after WroteRequest(nil) and failed redial before GotConn: getConn=%d gotConn=%d wroteReq=%d",
					getConnCalls.Load(), gotConnCalls.Load(), wroteReqCalls.Load())
			}

			c := e.SettlePassCounts()
			if c.Passes != 2 || c.Added["gt_1s"] != 1 || c.Added["le_5ms"] != 1 ||
				c.Status["none"] != 1 || c.Connection[PassConnNone] != 1 {
				t.Fatalf("settle counts after failed retry: %+v, want passes=2 gt_1s=1 le_5ms=1 status[none]=1 conn[none]=1", c)
			}
			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 {
				t.Fatalf("settle slow lines: %v", slowLines)
			}
			f := fields(t, slowLines[0])
			if f["status"] != "unreached" || f["connection"] != PassConnNone || f["phase"] != PassPhaseConn ||
				ms(t, f, "conn_ms") != 1500 || ms(t, f, "write_ms") != 0 ||
				ms(t, f, "python_ms") != 0 || ms(t, f, "total_ms") != 1500 || ms(t, f, "idle_ms") != 0 {
				t.Fatalf("settle slow line after failed retry: %v", f)
			}
		})
	})

	// Whether Python saw an attempt Go's transport retried cannot be told
	// from the edge, so the attempt's time is the connection's: added may
	// overstate it, never understate it.
	t.Run("python's time before a retry counts as the connection's", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var dropped atomic.Bool
			upstream, upPipe := newPipeServer(10989, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				if r.Header.Get("Idempotency-Key") != "" && dropped.CompareAndSwap(false, true) {
					// Python works on the settle for 1.2 s, then closes the
					// connection without answering.
					conn, _, err := http.NewResponseController(w).Hijack()
					if err != nil {
						return
					}
					time.Sleep(1200 * time.Millisecond)
					_ = conn.Close()
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			upTr := NewTransport(upPipe.dial)
			t.Cleanup(upTr.CloseIdleConnections)
			logs := &logLines{}
			e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Transport: upTr, Logf: logs.logf})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1
			srv, edgePipe := newPipeServer(10990, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			do := func(body io.Reader, key string) int {
				t.Helper()
				req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, body)
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set(TokenHeader, token)
				if key != "" {
					req.Header.Set("Idempotency-Key", key)
				}
				resp, err := client.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				return resp.StatusCode
			}
			// Warm one idle connection, so the settle reuses it and the
			// transport retries it when Python closes it unanswered.
			if got := do(strings.NewReader(`{"warm":1}`), ""); got != http.StatusOK {
				t.Fatalf("warm status = %d, want 200", got)
			}
			synctest.Wait()
			if got := do(http.NoBody, "settle-1"); got != http.StatusOK {
				t.Fatalf("status = %d, want 200 from the retry", got)
			}
			synctest.Wait()
			e.FlushPasses()
			if !dropped.Load() {
				t.Fatal("python never dropped the first attempt")
			}
			c := e.SettlePassCounts()
			if c.Passes != 2 || c.Added["le_5ms"] != 1 || c.Added["gt_1s"] != 1 || c.Status["200"] != 2 {
				t.Fatalf("settle counts = %+v, want two 200 passes, one in le_5ms and one in gt_1s", c)
			}
			slow := logs.with(settleSlowPrefix)
			if len(slow) != 2 {
				t.Fatalf("settle slow lines = %v, want 2", slow)
			}
			f := fields(t, slow[1])
			if ms(t, f, "conn_ms") != 1200 || ms(t, f, "python_ms") != 0 || ms(t, f, "total_ms") != 1200 {
				t.Fatalf("retried settle = %v, want conn_ms=1200 python_ms=0 total_ms=1200", f)
			}
		})
	})

	t.Run("retry keeps edge phase and ignores late writes and hooks from discarded conn", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c1, c2 := net.Pipe()
			defer c1.Close()
			defer c2.Close()

			t0 := time.Now()
			time.Sleep(2 * time.Millisecond)
			p := &passTrace{arrived: t0, forwarded: time.Now(), reqDone: context.Background().Done()}
			hooks := p.hooks()
			wc1 := &writeTimedConn{Conn: c1}

			// First attempt reuses an idle conn, fires WroteRequest(nil), and leaves a write pending.
			hooks.GetConn("upstream:80")
			hooks.GotConn(httptrace.GotConnInfo{Conn: wc1, Reused: true, WasIdle: true, IdleTime: 50 * time.Millisecond})
			hooks.WroteRequest(httptrace.WroteRequestInfo{})
			writeDone := make(chan struct{})
			go func() {
				defer close(writeDone)
				_, _ = wc1.Write([]byte("stale"))
			}()
			synctest.Wait()

			// Second attempt resets attempt-specific state and unbinds the discarded conn.
			hooks.GetConn("upstream:80")
			time.Sleep(1500 * time.Millisecond)

			s := p.phases(time.Now())
			if s.connection != PassConnNone || s.idle != 0 || s.slowest != PassPhaseConn ||
				s.edge != 2*time.Millisecond || s.conn != 1500*time.Millisecond ||
				s.write != 0 || s.python != 0 || s.response != 0 || s.total != 1502*time.Millisecond {
				t.Fatalf("phases during failed retry with 2ms edge overhead: %+v", s)
			}
			if got := addedBucket(max(0, s.total-s.python-s.body)); got != "gt_1s" {
				t.Fatalf("added bucket = %q, want gt_1s", got)
			}

			// A late WroteRequest(nil) from the discarded attempt before a new GotConn is ignored
			// even if the new GotConn lands at the same instant and the retry write never finishes.
			hooks.WroteRequest(httptrace.WroteRequestInfo{})
			c3, c4 := net.Pipe()
			defer c3.Close()
			defer c4.Close()
			wc2 := &writeTimedConn{Conn: c3}
			hooks.GotConn(httptrace.GotConnInfo{Conn: wc2})
			time.Sleep(50 * time.Millisecond)
			s = p.phases(time.Now())
			if s.write != 50*time.Millisecond || s.python != 0 {
				t.Fatalf("phases after late WroteRequest before GotConn: %+v, want write=50ms python=0", s)
			}

			// Once the second attempt writes and waits on Python, completing the
			// discarded connection's in-flight write must not turn python into write.
			hooks.WroteRequest(httptrace.WroteRequestInfo{})
			time.Sleep(200 * time.Millisecond)
			_ = c2.Close()
			<-writeDone
			p.at(func(now time.Time) { p.headers, p.status = now, http.StatusOK })

			s = p.phases(time.Now())
			if s.edge != 2*time.Millisecond || s.conn != 1500*time.Millisecond ||
				s.write != 50*time.Millisecond || s.python != 200*time.Millisecond ||
				s.response != 0 || s.connection != PassConnNew {
				t.Fatalf("phases after discarded conn write finished during retry python wait: %+v", s)
			}
		})
	})

	t.Run("prior attempt write error does not mask retry header before WroteRequest", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			t0 := time.Now()
			p := &passTrace{arrived: t0, forwarded: t0, reqDone: context.Background().Done()}
			hooks := p.hooks()

			hooks.GetConn("upstream:80")
			hooks.GotConn(httptrace.GotConnInfo{Reused: true, WasIdle: true})
			hooks.WroteRequest(httptrace.WroteRequestInfo{Err: io.ErrClosedPipe})

			hooks.GetConn("upstream:80")
			time.Sleep(10 * time.Millisecond)
			hooks.GotConn(httptrace.GotConnInfo{})
			time.Sleep(20 * time.Millisecond)
			p.at(func(now time.Time) { p.headers, p.status = now, http.StatusOK })
			time.Sleep(5 * time.Millisecond)

			s := p.phases(time.Now())
			if s.writeErrors != 1 || s.conn != 10*time.Millisecond || s.write != 20*time.Millisecond ||
				s.python != 0 || s.response != 5*time.Millisecond {
				t.Fatalf("phases when retry headers beat WroteRequest after prior write error: %+v", s)
			}
		})
	})
}

func TestPassCutAcrossAllThreeTimers(t *testing.T) {
	type timerSpec struct {
		name        string
		path        string
		body        string
		slowPrefix  string
		totalPrefix string
		timer       func(*Edge) *passTimer
		counts      func(*Edge) PassCounts
	}
	timers := []timerSpec{
		{
			name:        "authorize",
			path:        authorizePath,
			body:        authorizeBody,
			slowPrefix:  slowPrefix,
			totalPrefix: totalPrefix,
			timer:       func(e *Edge) *passTimer { return e.passes },
			counts:      (*Edge).PassCounts,
		},
		{
			name:        "settle",
			path:        settlePath,
			body:        `{}`,
			slowPrefix:  settleSlowPrefix,
			totalPrefix: settleTotalPrefix,
			timer:       func(e *Edge) *passTimer { return e.settlePasses },
			counts:      (*Edge).SettlePassCounts,
		},
		{
			name:        "heartbeat",
			path:        heartbeatPath,
			body:        `{}`,
			slowPrefix:  heartbeatSlowPrefix,
			totalPrefix: heartbeatTotalPrefix,
			timer:       func(e *Edge) *passTimer { return e.heartbeatPasses },
			counts:      (*Edge).HeartbeatPassCounts,
		},
	}

	assertCut := func(t *testing.T, spec timerSpec, e *Edge, logs *logLines,
		wantAborted, wantCut int64, wantStatus string, wantSlowStatus string) {
		t.Helper()
		c := spec.counts(e)
		if c.Passes != 1 || c.Aborted != wantAborted || c.Cut != wantCut || c.Status[wantStatus] != 1 {
			t.Fatalf("%s counts = %+v, want passes=1 aborted=%d cut=%d status[%s]=1",
				spec.name, c, wantAborted, wantCut, wantStatus)
		}
		slowLines := logs.with(spec.slowPrefix)
		if len(slowLines) != 1 {
			t.Fatalf("%s slow lines = %v, want 1", spec.name, slowLines)
		}
		order := fieldOrder(t, slowLines[0])
		abortedIdx := slices.Index(order, "aborted")
		if abortedIdx < 0 || abortedIdx+1 >= len(order) || order[abortedIdx+1] != "cut" {
			t.Fatalf("%s slow line field order = %v, want cut right after aborted (%s)",
				spec.name, order, slowLines[0])
		}
		f := fields(t, slowLines[0])
		wantAbortedStr := strconv.FormatBool(wantAborted == 1)
		wantCutStr := strconv.FormatBool(wantCut == 1)
		if f["status"] != wantSlowStatus || f["aborted"] != wantAbortedStr || f["cut"] != wantCutStr {
			t.Fatalf("%s slow line = %s, want status=%s aborted=%s cut=%s",
				spec.name, slowLines[0], wantSlowStatus, wantAbortedStr, wantCutStr)
		}
		totalLines := logs.with(spec.totalPrefix)
		if len(totalLines) != 2 || !strings.Contains(totalLines[0], " last=0 ") || !strings.Contains(totalLines[0], `"passes":0`) {
			t.Fatalf("%s total lines = %v, want start and final lines", spec.name, totalLines)
		}
		wantPrefix := fmt.Sprintf(`totals={"passes":1,"aborted":%d,"cut":%d,"added":{`, wantAborted, wantCut)
		wantStatusJSON := fmt.Sprintf(`"status":{%q:1}}`, wantStatus)
		if !strings.Contains(totalLines[1], " last=1 ") || !strings.Contains(totalLines[1], wantPrefix) ||
			!strings.Contains(totalLines[1], wantStatusJSON) {
			t.Fatalf("%s totals line = %s, want last=1, %s and %s", spec.name, totalLines[1], wantPrefix, wantStatusJSON)
		}
		t.Log(totalLines[1])
	}

	for _, spec := range timers {
		t.Run(spec.name, func(t *testing.T) {
			t.Run("caller_leaves_while_python_answers_not_cut", func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					pyEntered := make(chan struct{})
					releasePy := make(chan struct{})
					unblockPy := sync.OnceFunc(func() { close(releasePy) })
					defer unblockPy()

					h, logs := newTimedHarness(t, timedOpts{})
					spec.timer(h.edge).slow = -1
					h.respond = func(w http.ResponseWriter) {
						close(pyEntered)
						<-releasePy
						w.WriteHeader(http.StatusOK)
					}

					reqCtx, cancel := context.WithCancel(context.Background())
					req, err := http.NewRequestWithContext(reqCtx, http.MethodPost, h.server.URL+spec.path,
						strings.NewReader(spec.body))
					if err != nil {
						t.Fatal(err)
					}
					req.Header.Set(TokenHeader, token)

					reqDone := make(chan error, 1)
					go func() {
						resp, err := h.client.Do(req)
						if err == nil {
							_ = resp.Body.Close()
						}
						reqDone <- err
					}()

					<-pyEntered
					cancel()
					if err := <-reqDone; err == nil {
						t.Fatal("expected cancelled request to fail")
					}
					synctest.Wait()
					unblockPy()
					synctest.Wait()
					h.edge.FlushPasses()

					assertCut(t, spec, h.edge, logs, 0, 0, "none", "unreached")
				})
			})

			t.Run("caller_leaves_during_copy_not_cut", func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					releasePy := make(chan struct{})
					unblockPy := sync.OnceFunc(func() { close(releasePy) })
					defer unblockPy()

					h, logs := newTimedHarness(t, timedOpts{})
					spec.timer(h.edge).slow = -1
					h.respond = func(w http.ResponseWriter) {
						w.Header().Set("Content-Type", "application/json")
						w.Header().Set("Content-Length", "22")
						w.WriteHeader(http.StatusPaymentRequired)
						_, _ = w.Write([]byte(`{"error":`))
						w.(http.Flusher).Flush()
						<-releasePy
						_, _ = w.Write([]byte(`{"code":402}}`))
					}

					resp := h.send(t, http.MethodPost, spec.path, spec.body, map[string]string{TokenHeader: token})
					_ = resp.Body.Close()
					synctest.Wait()
					unblockPy()
					synctest.Wait()
					h.edge.FlushPasses()

					assertCut(t, spec, h.edge, logs, 1, 0, "402", "402")
				})
			})

			t.Run("python_connection_fails_while_caller_waits_is_cut", func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h, logs := newTimedHarness(t, timedOpts{closed: true})
					spec.timer(h.edge).slow = -1

					resp := h.send(t, http.MethodPost, spec.path, spec.body, map[string]string{TokenHeader: token})
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					if resp.StatusCode != http.StatusBadGateway {
						t.Fatalf("status = %d, want 502", resp.StatusCode)
					}
					synctest.Wait()
					h.edge.FlushPasses()

					assertCut(t, spec, h.edge, logs, 0, 1, "none", "unreached")
				})
			})

			t.Run("python_copy_breaks_off_while_caller_waits_is_cut", func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h, logs := newTimedHarness(t, timedOpts{})
					spec.timer(h.edge).slow = -1
					h.respond = func(w http.ResponseWriter) {
						w.Header().Set("Content-Type", "application/json")
						w.Header().Set("Content-Length", "100")
						w.WriteHeader(http.StatusPaymentRequired)
						_, _ = w.Write([]byte(`{"error":`))
						w.(http.Flusher).Flush()
						panic(http.ErrAbortHandler)
					}

					resp := h.send(t, http.MethodPost, spec.path, spec.body, map[string]string{TokenHeader: token})
					if body, err := io.ReadAll(resp.Body); err == nil {
						t.Fatalf("caller read broken answer whole: %q", body)
					}
					_ = resp.Body.Close()
					synctest.Wait()
					h.edge.FlushPasses()

					assertCut(t, spec, h.edge, logs, 1, 1, "402", "402")
				})
			})

			t.Run("python_answers_whole_while_caller_waits_not_cut", func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h, logs := newTimedHarness(t, timedOpts{})
					spec.timer(h.edge).slow = -1
					h.respond = func(w http.ResponseWriter) {
						w.WriteHeader(http.StatusBadGateway)
						_, _ = w.Write([]byte(`{"error":"upstream"}`))
					}

					resp := h.send(t, http.MethodPost, spec.path, spec.body, map[string]string{TokenHeader: token})
					_, _ = io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					synctest.Wait()
					h.edge.FlushPasses()

					assertCut(t, spec, h.edge, logs, 0, 0, "502", "502")
				})
			})
		})
	}
}

type lockCheckContext struct {
	context.Context
	cancel           context.CancelFunc
	doneSampled      *atomic.Bool
	pass             *atomic.Pointer[passTrace]
	checkedBeforeEnd *atomic.Int32
}

func (c lockCheckContext) Err() error {
	if p := c.pass.Load(); p != nil {
		if c.doneSampled.Load() {
			// Simulate a caller cancelling after done was taken, without
			// acquiring pass.mu.
			c.cancel()
		} else {
			c.checkedBeforeEnd.Add(1)
		}
	}
	return c.Context.Err()
}

func TestCallerLeavingAfterPassEndDoesNotChangeCut(t *testing.T) {
	newCaseEdge := func(t *testing.T, aborted bool) (*Edge, *logLines, *atomic.Pointer[passTrace]) {
		t.Helper()
		upstream, upPipe := newPipeServer(10471, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", "100")
			w.WriteHeader(http.StatusPaymentRequired)
			_, _ = w.Write([]byte(`{"error":`))
			w.(http.Flusher).Flush()
			panic(http.ErrAbortHandler)
		}))
		t.Cleanup(upstream.Close)
		if !aborted {
			upstream.Close()
		}
		target, err := url.Parse(upstream.URL)
		if err != nil {
			t.Fatal(err)
		}
		tr := NewTransport(upPipe.dial)
		t.Cleanup(tr.CloseIdleConnections)

		logs := &logLines{}
		e, err := New(Config{
			Token:     token,
			Upstream:  target,
			Boots:     &boots{},
			Transport: tr,
			Logf:      logs.logf,
		})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		e.passes.slow = -1

		var captured atomic.Pointer[passTrace]
		baseTr := e.proxy.Transport
		e.proxy.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if p, ok := r.Context().Value(passKey{}).(*passTrace); ok {
				captured.Store(p)
			}
			return baseTr.RoundTrip(r)
		})
		return e, logs, &captured
	}

	serveAllowAbort := func(t *testing.T, e *Edge, w http.ResponseWriter, req *http.Request, wantAbort bool) {
		t.Helper()
		if w == nil {
			w = httptest.NewRecorder()
		}
		var gotPanic any
		func() {
			defer func() {
				gotPanic = recover()
			}()
			e.ServeHTTP(w, req)
		}()
		if wantAbort {
			if gotPanic != http.ErrAbortHandler {
				t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
			}
		} else if gotPanic != nil {
			t.Fatalf("unexpected panic: %v", gotPanic)
		}
	}

	for _, tc := range []struct {
		name        string
		aborted     bool
		wantAborted int64
		wantStatus  string
	}{
		{"none_python_unreached", false, 0, "none"},
		{"aborted_python_copy_break", true, 1, "402"},
	} {
		t.Run(tc.name+"/caller_cancels_after_finish_while_observe_waits", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				e, logs, captured := newCaseEdge(t, tc.aborted)
				var responseWritten atomic.Bool
				// When RoundTrip fails, caller state is sampled before the
				// local 502 is written; on a copy break, wait until the first
				// response chunk is written so write-side checks are ignored.
				responseWritten.Store(!tc.aborted)
				callerStateSampled := make(chan struct{})
				var once sync.Once

				reqCtx, cancelReq := context.WithCancel(context.Background())
				defer cancelReq()
				wrappedCtx := finishCheckContext{
					Context: context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}),
					ready:   &responseWritten,
					pass:    captured,
					onErr:   func() { once.Do(func() { close(callerStateSampled) }) },
				}
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+authorizePath, http.NoBody).
					WithContext(wrappedCtx)
				req.Header.Set(TokenHeader, token)
				sw := &signalResponseWriter{
					ResponseRecorder: httptest.NewRecorder(),
					onWrite:          func() { responseWritten.Store(true) },
				}

				// Hold the timer's lock so finish waits after sampling caller state
				// and before taking the pass's end time.
				e.passes.mu.Lock()
				served := make(chan struct{})
				go func() {
					defer close(served)
					serveAllowAbort(t, e, sw, req, tc.aborted)
				}()

				<-callerStateSampled
				p := captured.Load()
				if p == nil {
					e.passes.mu.Unlock()
					t.Fatal("pass trace was not captured")
				}
				// The caller's state is read; verify done is not taken while the
				// timer lock is held.
				p.mu.Lock()
				endedBeforeLock := p.ended
				p.mu.Unlock()
				if !endedBeforeLock.IsZero() {
					e.passes.mu.Unlock()
					t.Fatalf("pass.ended = %s while timer lock was held, want zero", endedBeforeLock)
				}
				cancelReq()
				e.passes.mu.Unlock()

				<-served
				p.mu.Lock()
				ended := p.ended
				p.mu.Unlock()
				if ended.IsZero() {
					t.Fatal("pass.ended was zero after ServeHTTP returned")
				}
				synctest.Wait()
				e.FlushPasses()

				c := e.PassCounts()
				if c.Passes != 1 || c.Aborted != tc.wantAborted || c.Cut != 1 || c.Status[tc.wantStatus] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=%d cut=1 status[%s]=1",
						c, tc.wantAborted, tc.wantStatus)
				}
				if s := p.phases(ended); s.callerDone {
					t.Fatalf("snapshotted callerDone changed after post-end cancel: %+v", s)
				}
				slowLines := logs.with(slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["cut"] != "true" {
					t.Fatalf("slow lines = %v, want cut=true", slowLines)
				}
				totals := logs.with(totalPrefix)
				wantCut := fmt.Sprintf(`"aborted":%d,"cut":1,`, tc.wantAborted)
				if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") ||
					!strings.Contains(totals[1], " last=1 ") || !strings.Contains(totals[1], wantCut) {
					t.Fatalf("totals = %v, want start line and last=1 with %s", totals, wantCut)
				}
			})
		})

		t.Run(tc.name+"/caller_cancels_when_end_time_is_recorded_without_lock", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				e, logs, captured := newCaseEdge(t, tc.aborted)
				reqCtx, cancelReq := context.WithCancel(context.Background())
				defer cancelReq()

				// Cancel the caller context without acquiring pass.mu right when
				// finish records done under pt.mu and pass.mu. If finish reads
				// ctx.Err() after taking done, this cancellation erases cut.
				var cancelledOnDone atomic.Bool
				e.passes.clock = func() time.Time {
					now := time.Now()
					if p := captured.Load(); p != nil {
						if !e.passes.mu.TryLock() {
							if !p.mu.TryLock() {
								if cancelledOnDone.CompareAndSwap(false, true) {
									cancelReq()
								}
							} else {
								p.mu.Unlock()
							}
						} else {
							e.passes.mu.Unlock()
						}
					}
					return now
				}

				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+authorizePath, http.NoBody).
					WithContext(context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}))
				req.Header.Set(TokenHeader, token)

				serveAllowAbort(t, e, nil, req, tc.aborted)
				if !cancelledOnDone.Load() {
					t.Fatal("end time was not recorded under timer and pass locks")
				}
				synctest.Wait()
				e.FlushPasses()

				c := e.PassCounts()
				if c.Passes != 1 || c.Aborted != tc.wantAborted || c.Cut != 1 || c.Status[tc.wantStatus] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=%d cut=1 status[%s]=1",
						c, tc.wantAborted, tc.wantStatus)
				}
				slowLines := logs.with(slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["cut"] != "true" {
					t.Fatalf("slow lines = %v, want cut=true", slowLines)
				}
				totals := logs.with(totalPrefix)
				wantCut := fmt.Sprintf(`"aborted":%d,"cut":1,`, tc.wantAborted)
				if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") ||
					!strings.Contains(totals[1], " last=1 ") || !strings.Contains(totals[1], wantCut) {
					t.Fatalf("totals = %v, want start line and last=1 with %s", totals, wantCut)
				}
			})
		})

		t.Run(tc.name+"/context_state_is_sampled_before_end_time", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				e, logs, captured := newCaseEdge(t, tc.aborted)
				reqCtx, cancelReq := context.WithCancel(context.Background())
				defer cancelReq()

				var doneSampled atomic.Bool
				var checkedBeforeEnd atomic.Int32
				e.passes.clock = func() time.Time {
					now := time.Now()
					if p := captured.Load(); p != nil {
						if !e.passes.mu.TryLock() {
							if !p.mu.TryLock() {
								if doneSampled.CompareAndSwap(false, true) {
									cancelReq()
								}
							} else {
								p.mu.Unlock()
							}
						} else {
							e.passes.mu.Unlock()
						}
					}
					return now
				}

				wrappedCtx := lockCheckContext{
					Context:          context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}),
					cancel:           cancelReq,
					doneSampled:      &doneSampled,
					pass:             captured,
					checkedBeforeEnd: &checkedBeforeEnd,
				}
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+authorizePath, http.NoBody).WithContext(wrappedCtx)
				req.Header.Set(TokenHeader, token)

				serveAllowAbort(t, e, nil, req, tc.aborted)
				if !doneSampled.Load() {
					t.Fatal("end time was not recorded under timer and pass locks")
				}
				synctest.Wait()
				e.FlushPasses()

				if checkedBeforeEnd.Load() < 1 {
					t.Fatal("incoming context state was not checked before end time in finish")
				}
				c := e.PassCounts()
				if c.Passes != 1 || c.Aborted != tc.wantAborted || c.Cut != 1 || c.Status[tc.wantStatus] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=%d cut=1 status[%s]=1",
						c, tc.wantAborted, tc.wantStatus)
				}
				slowLines := logs.with(slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["cut"] != "true" {
					t.Fatalf("slow lines = %v, want cut=true", slowLines)
				}
				totals := logs.with(totalPrefix)
				wantCut := fmt.Sprintf(`"aborted":%d,"cut":1,`, tc.wantAborted)
				if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") ||
					!strings.Contains(totals[1], " last=1 ") || !strings.Contains(totals[1], wantCut) {
					t.Fatalf("totals = %v, want start line and last=1 with %s", totals, wantCut)
				}
			})
		})
	}
}

type failWriteResponse struct {
	header http.Header
	code   int
}

func (w *failWriteResponse) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}

func (w *failWriteResponse) WriteHeader(code int) { w.code = code }

func (w *failWriteResponse) Write([]byte) (int, error) { return 0, errors.New("broken pipe") }

type failFlushResponse struct {
	header  http.Header
	code    int
	flushes int
}

func (w *failFlushResponse) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}

func (w *failFlushResponse) WriteHeader(code int) { w.code = code }

func (w *failFlushResponse) Write(p []byte) (int, error) { return len(p), nil }

func (w *failFlushResponse) FlushError() error {
	w.flushes++
	return errors.New("broken pipe")
}

type plainResponse struct {
	header http.Header
	code   int
}

func (w *plainResponse) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}

func (w *plainResponse) WriteHeader(code int) { w.code = code }

func (w *plainResponse) Write(p []byte) (int, error) { return len(p), nil }

func TestFailedCallerWriteCountsCallerGoneNotCut(t *testing.T) {
	type timerSpec struct {
		name        string
		path        string
		slowPrefix  string
		totalPrefix string
		timer       func(*Edge) *passTimer
		counts      func(*Edge) PassCounts
	}
	timers := []timerSpec{
		{"authorize", authorizePath, slowPrefix, totalPrefix,
			func(e *Edge) *passTimer { return e.passes }, (*Edge).PassCounts},
		{"settle", settlePath, settleSlowPrefix, settleTotalPrefix,
			func(e *Edge) *passTimer { return e.settlePasses }, (*Edge).SettlePassCounts},
		{"heartbeat", heartbeatPath, heartbeatSlowPrefix, heartbeatTotalPrefix,
			func(e *Edge) *passTimer { return e.heartbeatPasses }, (*Edge).HeartbeatPassCounts},
	}

	for _, spec := range timers {
		t.Run(spec.name+"/write_error_before_context_cancel_is_not_cut", func(t *testing.T) {
			for _, protoMajor := range []int{1, 2} {
				t.Run(fmt.Sprintf("http%d", protoMajor), func(t *testing.T) {
					bubble.Test(t, func(t *testing.T) {
						upstream, upPipe := newPipeServer(10473, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							_, _ = io.ReadAll(r.Body)
							w.Header().Set("Content-Type", "application/json")
							w.WriteHeader(http.StatusOK)
							_, _ = w.Write([]byte(`{"ok":true}`))
						}))
						t.Cleanup(upstream.Close)
						target, err := url.Parse(upstream.URL)
						if err != nil {
							t.Fatal(err)
						}
						tr := NewTransport(upPipe.dial)
						t.Cleanup(tr.CloseIdleConnections)

						logs := &logLines{}
						e, err := New(Config{
							Token:     token,
							Upstream:  target,
							Boots:     &boots{},
							Transport: tr,
							Logf:      logs.logf,
						})
						if err != nil {
							t.Fatal(err)
						}
						t.Cleanup(e.FlushPasses)
						spec.timer(e).slow = -1

						// Use http.NoBody (caller == nil) and both HTTP/1 and HTTP/2
						// to verify the response wrapper observes failed writes on
						// every timed pass.
						reqCtx := context.WithValue(context.Background(), http.ServerContextKey, &http.Server{})
						req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).WithContext(reqCtx)
						req.ProtoMajor = protoMajor
						req.Header.Set(TokenHeader, token)

						var gotPanic any
						func() {
							defer func() { gotPanic = recover() }()
							e.ServeHTTP(&failWriteResponse{}, req)
						}()
						if gotPanic != http.ErrAbortHandler {
							t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
						}
						if req.Context().Err() != nil {
							t.Fatalf("request context unexpectedly cancelled: %v", req.Context().Err())
						}
						synctest.Wait()
						e.FlushPasses()

						c := spec.counts(e)
						if c.Passes != 1 || c.Aborted != 1 || c.Cut != 0 || c.Status["200"] != 1 {
							t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=0 status[200]=1", c)
						}
						slowLines := logs.with(spec.slowPrefix)
						if len(slowLines) != 1 || fields(t, slowLines[0])["aborted"] != "true" ||
							fields(t, slowLines[0])["cut"] != "false" {
							t.Fatalf("slow lines = %v, want aborted=true cut=false", slowLines)
						}
						totals := logs.with(spec.totalPrefix)
						if len(totals) != 2 || !strings.Contains(totals[1], `"aborted":1,"cut":0,`) {
							t.Fatalf("totals = %v, want aborted=1 cut=0", totals)
						}
					})
				})
			}
		})
	}

	t.Run("flush_error_before_context_cancel_is_not_cut", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10474, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			tr := NewTransport(upPipe.dial)
			t.Cleanup(tr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			reqCtx := context.WithValue(context.Background(), http.ServerContextKey, &http.Server{})
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, http.NoBody).WithContext(reqCtx)
			req.Header.Set(TokenHeader, token)

			var gotPanic any
			func() {
				defer func() { gotPanic = recover() }()
				e.ServeHTTP(&failFlushResponse{}, req)
			}()
			if gotPanic != http.ErrAbortHandler {
				t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
			}
			synctest.Wait()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Aborted != 1 || c.Cut != 0 || c.Status["200"] != 1 {
				t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=0 status[200]=1", c)
			}
		})
	})

	t.Run("unsupported_flush_does_not_clear_cut", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10475, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "100")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":`))
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			tr := NewTransport(upPipe.dial)
			t.Cleanup(tr.CloseIdleConnections)

			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      func(string, ...any) {},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			reqCtx := context.WithValue(context.Background(), http.ServerContextKey, &http.Server{})
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, http.NoBody).WithContext(reqCtx)
			req.Header.Set(TokenHeader, token)

			var gotPanic any
			func() {
				defer func() { gotPanic = recover() }()
				e.ServeHTTP(&plainResponse{}, req)
			}()
			if gotPanic != http.ErrAbortHandler {
				t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
			}
			synctest.Wait()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 || c.Status["200"] != 1 {
				t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=1 status[200]=1", c)
			}
		})
	})

	for _, spec := range timers {
		t.Run(spec.name+"/complete_single_chunk_flush_error_counts_aborted_not_cut", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(10480, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				tr := NewTransport(upPipe.dial)
				t.Cleanup(tr.CloseIdleConnections)

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Transport: tr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				spec.timer(e).slow = -1

				reqCtx := context.WithValue(context.Background(), http.ServerContextKey, &http.Server{})
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).WithContext(reqCtx)
				req.Header.Set(TokenHeader, token)

				rw := &failFlushResponse{}
				e.ServeHTTP(rw, req)
				if rw.flushes < 1 {
					t.Fatalf("flush calls = %d, want >= 1", rw.flushes)
				}
				if req.Context().Err() != nil {
					t.Fatalf("request context unexpectedly cancelled: %v", req.Context().Err())
				}
				synctest.Wait()
				e.FlushPasses()

				c := spec.counts(e)
				if c.Passes != 1 || c.Aborted != 1 || c.Cut != 0 || c.Status["200"] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=0 status[200]=1", c)
				}
				slowLines := logs.with(spec.slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["status"] != "200" ||
					fields(t, slowLines[0])["aborted"] != "true" || fields(t, slowLines[0])["cut"] != "false" {
					t.Fatalf("slow lines = %v, want status=200 aborted=true cut=false", slowLines)
				}
				totals := logs.with(spec.totalPrefix)
				if len(totals) != 2 || !strings.Contains(totals[1], `"passes":1,"aborted":1,"cut":0,`) ||
					!strings.Contains(totals[1], `"status":{"200":1}}`) {
					t.Fatalf("totals = %v, want passes=1 aborted=1 cut=0 status 200=1", totals)
				}
			})
		})
	}

	t.Run("complete_single_chunk_unsupported_flush_is_not_aborted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10481, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			tr := NewTransport(upPipe.dial)
			t.Cleanup(tr.CloseIdleConnections)

			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      func(string, ...any) {},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			reqCtx := context.WithValue(context.Background(), http.ServerContextKey, &http.Server{})
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, http.NoBody).WithContext(reqCtx)
			req.Header.Set(TokenHeader, token)

			e.ServeHTTP(&plainResponse{}, req)
			synctest.Wait()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 || c.Status["200"] != 1 {
				t.Fatalf("counts = %+v, want passes=1 aborted=0 cut=0 status[200]=1", c)
			}
		})
	})
}

func TestTransportPanicBeforeHeadersCountsNoneNotAborted(t *testing.T) {
	type timerSpec struct {
		name        string
		path        string
		body        string
		slowPrefix  string
		totalPrefix string
		timer       func(*Edge) *passTimer
		counts      func(*Edge) PassCounts
	}
	timers := []timerSpec{
		{"authorize", authorizePath, authorizeBody, slowPrefix, totalPrefix,
			func(e *Edge) *passTimer { return e.passes }, (*Edge).PassCounts},
		{"settle", settlePath, `{}`, settleSlowPrefix, settleTotalPrefix,
			func(e *Edge) *passTimer { return e.settlePasses }, (*Edge).SettlePassCounts},
		{"heartbeat", heartbeatPath, `{}`, heartbeatSlowPrefix, heartbeatTotalPrefix,
			func(e *Edge) *passTimer { return e.heartbeatPasses }, (*Edge).HeartbeatPassCounts},
	}

	for _, spec := range timers {
		for _, callerCancelled := range []bool{false, true} {
			name := spec.name + "/caller_waiting"
			wantCut := int64(1)
			wantCutStr := "true"
			if callerCancelled {
				name = spec.name + "/caller_cancelled"
				wantCut = 0
				wantCutStr = "false"
			}
			t.Run(name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					target, err := url.Parse("http://python.internal")
					if err != nil {
						t.Fatal(err)
					}
					logs := &logLines{}
					e, err := New(Config{
						Token:    token,
						Upstream: target,
						Boots:    &boots{},
						Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
							panic("transport panic before headers")
						}),
						Logf: logs.logf,
					})
					if err != nil {
						t.Fatal(err)
					}
					t.Cleanup(e.FlushPasses)
					spec.timer(e).slow = -1

					reqCtx, cancel := context.WithCancel(context.Background())
					defer cancel()
					if callerCancelled {
						cancel()
					}
					req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path,
						strings.NewReader(spec.body)).WithContext(reqCtx)
					req.Header.Set(TokenHeader, token)

					var gotPanic any
					func() {
						defer func() { gotPanic = recover() }()
						e.ServeHTTP(httptest.NewRecorder(), req)
					}()
					if gotPanic != "transport panic before headers" {
						t.Fatalf("panic = %v, want transport panic before headers", gotPanic)
					}
					synctest.Wait()
					e.FlushPasses()

					c := spec.counts(e)
					if c.Passes != 1 || c.Aborted != 0 || c.Cut != wantCut || c.Status["none"] != 1 {
						t.Fatalf("counts = %+v, want passes=1 aborted=0 cut=%d status[none]=1", c, wantCut)
					}
					slowLines := logs.with(spec.slowPrefix)
					if len(slowLines) != 1 {
						t.Fatalf("slow lines = %v, want 1", slowLines)
					}
					f := fields(t, slowLines[0])
					if f["status"] != "unreached" || f["aborted"] != "false" || f["cut"] != wantCutStr {
						t.Fatalf("slow line = %s, want status=unreached aborted=false cut=%s", slowLines[0], wantCutStr)
					}
					totals := logs.with(spec.totalPrefix)
					wantTotals := fmt.Sprintf(`totals={"passes":1,"aborted":0,"cut":%d,"added":{`, wantCut)
					if len(totals) != 2 || !strings.Contains(totals[1], wantTotals) ||
						!strings.Contains(totals[1], `"status":{"none":1}}`) {
						t.Fatalf("totals = %v, want last=1 with %s and status none=1", totals, wantTotals)
					}
				})
			})
		}
	}
}

func TestLocalProxyRefusalPreservesKeepAlive(t *testing.T) {
	for _, tc := range []struct {
		name   string
		path   string
		body   string
		counts func(*Edge) PassCounts
	}{
		{"settle", settlePath, `{}`, (*Edge).SettlePassCounts},
		{"authorize", authorizePath, authorizeBody, (*Edge).PassCounts},
		{"heartbeat", heartbeatPath, `{}`, (*Edge).HeartbeatPassCounts},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(10476, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				var entered atomic.Int32
				baseTr := NewTransport(upPipe.dial)
				t.Cleanup(baseTr.CloseIdleConnections)

				e, err := New(Config{
					Token:    token,
					Upstream: target,
					Boots:    &boots{},
					Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
						entered.Add(1)
						return baseTr.RoundTrip(r)
					}),
					Logf: func(string, ...any) {},
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)

				srv, edgePipe := newPipeServer(10477, false, nil, e)
				t.Cleanup(srv.Close)

				rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				defer rawConn.Close()
				br := bufio.NewReader(rawConn)

				// Request 1 is refused locally by ReverseProxy before RoundTrip
				// because Upgrade holds a non-printable byte. The edge must not
				// add Connection: close on an uncounted request, so Go drains
				// the small body and keeps the HTTP/1.1 connection alive.
				badReq := fmt.Sprintf(
					"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\n"+
						"Connection: Upgrade\r\nUpgrade: h2c\tbad\r\nContent-Length: %d\r\n\r\n%s",
					tc.path, TokenHeader, token, len(tc.body), tc.body,
				)
				if _, err := io.WriteString(rawConn, badReq); err != nil {
					t.Fatal(err)
				}
				resp1, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read refused response: %v", err)
				}
				_, _ = io.ReadAll(resp1.Body)
				_ = resp1.Body.Close()
				if resp1.StatusCode != http.StatusBadGateway {
					t.Fatalf("refused status = %d, want 502", resp1.StatusCode)
				}
				if resp1.Close || strings.EqualFold(resp1.Header.Get("Connection"), "close") {
					t.Fatalf("local proxy refusal set Connection: close (close=%v headers=%v)", resp1.Close, resp1.Header)
				}
				if entered.Load() != 0 {
					t.Fatalf("RoundTrip entered %d times on local refusal, want 0", entered.Load())
				}
				if c := tc.counts(e); c.Passes != 0 {
					t.Fatalf("counts after local refusal = %+v, want passes=0", c)
				}

				// Request 2 reuses the exact same HTTP/1.1 connection.
				okReq := fmt.Sprintf(
					"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Length: %d\r\n\r\n%s",
					tc.path, TokenHeader, token, len(tc.body), tc.body,
				)
				if _, err := io.WriteString(rawConn, okReq); err != nil {
					t.Fatalf("write second request on reused conn: %v", err)
				}
				resp2, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read second response on reused conn: %v", err)
				}
				_, _ = io.ReadAll(resp2.Body)
				_ = resp2.Body.Close()
				if resp2.StatusCode != http.StatusOK || resp2.Close {
					t.Fatalf("second request on reused conn: status=%d close=%v", resp2.StatusCode, resp2.Close)
				}
				synctest.Wait()
				if entered.Load() != 1 {
					t.Fatalf("RoundTrip entered %d times after second request, want 1", entered.Load())
				}
				if c := tc.counts(e); c.Passes != 1 || c.Status["200"] != 1 {
					t.Fatalf("counts after second request = %+v, want passes=1 status[200]=1", c)
				}
			})
		})
	}
}

func TestRefusedDialPreservesKeepAlive(t *testing.T) {
	for _, tc := range []struct {
		name   string
		path   string
		body   string
		counts func(*Edge) PassCounts
	}{
		{"settle", settlePath, `{}`, (*Edge).SettlePassCounts},
		{"authorize", authorizePath, authorizeBody, (*Edge).PassCounts},
		{"heartbeat", heartbeatPath, `{}`, (*Edge).HeartbeatPassCounts},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(10478, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				var failDial atomic.Bool
				var entered atomic.Int32
				baseTr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if failDial.Load() {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				})
				t.Cleanup(baseTr.CloseIdleConnections)

				e, err := New(Config{
					Token:    token,
					Upstream: target,
					Boots:    &boots{},
					Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
						entered.Add(1)
						return baseTr.RoundTrip(r)
					}),
					Logf: func(string, ...any) {},
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)

				srv, edgePipe := newPipeServer(10479, false, nil, e)
				t.Cleanup(srv.Close)

				rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				defer rawConn.Close()
				br := bufio.NewReader(rawConn)

				// Request 1 enters RoundTrip and hits a refused upstream dial
				// before the transport ever reads the request body. The edge
				// must not set Connection: close, so Go drains the small body
				// and reuses the HTTP/1.1 connection.
				failDial.Store(true)
				req := fmt.Sprintf(
					"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Length: %d\r\n\r\n%s",
					tc.path, TokenHeader, token, len(tc.body), tc.body,
				)
				if _, err := io.WriteString(rawConn, req); err != nil {
					t.Fatal(err)
				}
				resp1, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read refused-dial response: %v", err)
				}
				_, _ = io.ReadAll(resp1.Body)
				_ = resp1.Body.Close()
				if resp1.StatusCode != http.StatusBadGateway {
					t.Fatalf("refused-dial status = %d, want 502", resp1.StatusCode)
				}
				if resp1.Close || strings.EqualFold(resp1.Header.Get("Connection"), "close") {
					t.Fatalf("refused dial set Connection: close (close=%v headers=%v)", resp1.Close, resp1.Header)
				}
				synctest.Wait()
				if entered.Load() != 1 {
					t.Fatalf("RoundTrip entered %d times on refused dial, want 1", entered.Load())
				}
				if c := tc.counts(e); c.Passes != 1 || c.Aborted != 0 || c.Cut != 1 || c.Status["none"] != 1 {
					t.Fatalf("counts after refused dial = %+v, want passes=1 aborted=0 cut=1 status[none]=1", c)
				}

				// Request 2 reuses the exact same HTTP/1.1 connection once
				// upstream accepts connections again.
				failDial.Store(false)
				if _, err := io.WriteString(rawConn, req); err != nil {
					t.Fatalf("write second request on reused conn: %v", err)
				}
				resp2, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read second response on reused conn: %v", err)
				}
				_, _ = io.ReadAll(resp2.Body)
				_ = resp2.Body.Close()
				if resp2.StatusCode != http.StatusOK || resp2.Close ||
					strings.EqualFold(resp2.Header.Get("Connection"), "close") {
					t.Fatalf("second request on reused conn: status=%d close=%v headers=%v",
						resp2.StatusCode, resp2.Close, resp2.Header)
				}
				synctest.Wait()
				if entered.Load() != 2 {
					t.Fatalf("RoundTrip entered %d times after second request, want 2", entered.Load())
				}
				if c := tc.counts(e); c.Passes != 2 || c.Aborted != 0 || c.Cut != 1 ||
					c.Status["none"] != 1 || c.Status["200"] != 1 {
					t.Fatalf("counts after second request = %+v, want passes=2 cut=1 status[none]=1 status[200]=1", c)
				}
			})
		})
	}

	t.Run("answer_before_body_read_preserves_keep_alive", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10482, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			var earlyAnswer atomic.Bool
			baseTr := NewTransport(upPipe.dial)
			t.Cleanup(baseTr.CloseIdleConnections)

			e, err := New(Config{
				Token:    token,
				Upstream: target,
				Boots:    &boots{},
				Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					if earlyAnswer.Load() {
						body := `{"error":"busy"}`
						return &http.Response{
							StatusCode:    http.StatusServiceUnavailable,
							ProtoMajor:    1,
							ProtoMinor:    1,
							Header:        http.Header{"Content-Type": []string{"application/json"}},
							ContentLength: int64(len(body)),
							Body:          io.NopCloser(strings.NewReader(body)),
							Request:       r,
						}, nil
					}
					return baseTr.RoundTrip(r)
				}),
				Logf: func(string, ...any) {},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			srv, edgePipe := newPipeServer(10483, false, nil, e)
			t.Cleanup(srv.Close)

			rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer rawConn.Close()
			br := bufio.NewReader(rawConn)

			req := fmt.Sprintf(
				"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Length: 2\r\n\r\n{}",
				settlePath, TokenHeader, token,
			)
			earlyAnswer.Store(true)
			if _, err := io.WriteString(rawConn, req); err != nil {
				t.Fatal(err)
			}
			resp1, err := http.ReadResponse(br, nil)
			if err != nil {
				t.Fatalf("read early answer: %v", err)
			}
			_, _ = io.ReadAll(resp1.Body)
			_ = resp1.Body.Close()
			if resp1.StatusCode != http.StatusServiceUnavailable {
				t.Fatalf("early answer status = %d, want 503", resp1.StatusCode)
			}
			if resp1.Close || strings.EqualFold(resp1.Header.Get("Connection"), "close") {
				t.Fatalf("answer before body read set Connection: close (close=%v headers=%v)", resp1.Close, resp1.Header)
			}

			earlyAnswer.Store(false)
			if _, err := io.WriteString(rawConn, req); err != nil {
				t.Fatalf("write second request on reused conn: %v", err)
			}
			resp2, err := http.ReadResponse(br, nil)
			if err != nil {
				t.Fatalf("read second response on reused conn: %v", err)
			}
			_, _ = io.ReadAll(resp2.Body)
			_ = resp2.Body.Close()
			if resp2.StatusCode != http.StatusOK || resp2.Close {
				t.Fatalf("second request on reused conn: status=%d close=%v", resp2.StatusCode, resp2.Close)
			}
		})
	})
}

func TestBlockedStartupWriteDoesNotDelayFirstMinuteSnapshot(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		var clockMu sync.Mutex
		startedAt := time.Date(2026, 12, 22, 10, 59, 55, 0, time.UTC)
		unblockedAt := time.Date(2026, 12, 22, 11, 1, 5, 0, time.UTC)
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

		inStartWrite := make(chan struct{})
		var startOnce sync.Once
		releaseStart := make(chan struct{})
		unblockStart := sync.OnceFunc(func() { close(releaseStart) })
		defer unblockStart()

		logs := &logLines{}
		logf := func(format string, args ...any) {
			line := fmt.Sprintf(format, args...)
			if strings.HasPrefix(line, totalPrefix) && strings.Contains(line, " last=0 ") {
				startOnce.Do(func() {
					close(inStartWrite)
					<-releaseStart
				})
			}
			logs.logf("%s", line)
		}

		upstream, err := url.Parse("http://python.internal")
		if err != nil {
			t.Fatal(err)
		}
		e, err := New(Config{
			Token:       token,
			Upstream:    upstream,
			Boots:       &boots{},
			Clock:       getClock,
			Logf:        logf,
			ShadowEvery: time.Minute,
		})
		if err != nil {
			t.Fatal(err)
		}

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			e.Run(runCtx)
			close(runDone)
		}()
		defer func() {
			unblockStart()
			cancelRun()
			<-runDone
			e.FlushPasses()
		}()

		// Startup write begins at 10:59:55 and stays blocked past the first
		// minute tick until 11:01:05.
		<-inStartWrite
		setClock(unblockedAt)
		time.Sleep(70 * time.Second)
		bubbleUnblocked := time.Now()
		unblockStart()
		synctest.Wait()

		// Because the minute ticker started before the initial batch write,
		// the first periodic snapshot fires immediately at 11:01:05 instead of
		// waiting another minute until 11:02:05.
		if elapsed := time.Since(bubbleUnblocked); elapsed != 0 {
			t.Fatalf("elapsed after unblock = %v, want 0", elapsed)
		}
		wantStartMS := strconv.FormatInt(startedAt.UnixMilli(), 10)
		wantUnblockMS := strconv.FormatInt(unblockedAt.UnixMilli(), 10)
		for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
			got := logs.with(prefix)
			if len(got) != 2 {
				t.Fatalf("%q lines at 11:01:05 = %d, want 2 (start + immediate minute 1): %v", prefix, len(got), got)
			}
			f0 := fields(t, got[0])
			f1 := fields(t, got[1])
			if f0["started_ms"] != wantStartMS || f0["at_ms"] != wantStartMS || f0["last"] != "0" ||
				!strings.Contains(got[0], `"passes":0`) {
				t.Fatalf("%q start line = %s, want started_ms=%s at_ms=%s last=0 passes=0",
					prefix, got[0], wantStartMS, wantStartMS)
			}
			if f1["started_ms"] != wantStartMS || f1["at_ms"] != wantUnblockMS || f1["last"] != "0" {
				t.Fatalf("%q first periodic line = %s, want started_ms=%s at_ms=%s last=0",
					prefix, got[1], wantStartMS, wantUnblockMS)
			}
		}
	})
}

func TestPassTotalsStartLineWrittenAtRunBeforeFirstMinute(t *testing.T) {
	zeroTotals := `{"passes":0,"aborted":0,"cut":0,"added":{"le_5ms":0,"le_10ms":0,"le_25ms":0,"le_50ms":0,` +
		`"le_100ms":0,"le_250ms":0,"le_1s":0,"gt_1s":0},"status":{}}`

	t.Run("idle_process_writes_start_line_at_once_on_all_three_timers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var clockMu sync.Mutex
			now := time.UnixMilli(1_788_307_140_000).UTC()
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

			upstream, err := url.Parse("http://python.internal")
			if err != nil {
				t.Fatal(err)
			}
			logs := &logLines{}
			e, err := New(Config{
				Token:       token,
				Upstream:    upstream,
				Boots:       &boots{},
				Clock:       getClock,
				Logf:        logs.logf,
				ShadowEvery: time.Minute,
			})
			if err != nil {
				t.Fatal(err)
			}

			// Advance the wall clock before Run starts; the start line stays at
			// creation time while minute 1 reflects the later clock.
			setClock(time.UnixMilli(1_788_307_140_500).UTC())
			bubbleStart := time.Now()
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				e.Run(runCtx)
				close(runDone)
			}()
			t.Cleanup(func() {
				cancelRun()
				<-runDone
				e.FlushPasses()
			})

			synctest.Wait()
			if elapsed := time.Since(bubbleStart); elapsed != 0 {
				t.Fatalf("elapsed = %v before start line, want 0", elapsed)
			}
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				want := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 1 || got[0] != want {
					t.Fatalf("start line %q:\n got: %v\nwant: [%s]", prefix, got, want)
				}
				t.Log(got[0])
			}
			for _, prefix := range []string{countsPrefix, settleCountsPrefix, heartbeatCountsPrefix} {
				if got := logs.with(prefix); len(got) != 0 {
					t.Fatalf("idle start wrote period counts %q: %v", prefix, got)
				}
			}

			// 59 seconds later, still only the start line on all three timers.
			time.Sleep(59 * time.Second)
			synctest.Wait()
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				if got := logs.with(prefix); len(got) != 1 {
					t.Fatalf("before first minute %q lines = %d, want 1: %v", prefix, len(got), got)
				}
			}

			// At one full minute, the first periodic line lands.
			setClock(time.UnixMilli(1_788_307_200_500).UTC())
			time.Sleep(time.Second)
			synctest.Wait()
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				want := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307200500 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 2 || got[1] != want {
					t.Fatalf("minute 1 %q:\n got: %v\nwant: %s", prefix, got, want)
				}
			}

			cancelRun()
			<-runDone
			setClock(time.UnixMilli(1_788_307_210_000).UTC())
			e.FlushPasses()
			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				want := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=1 at_ms=1788307210000 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 3 || got[2] != want {
					t.Fatalf("shutdown %q:\n got: %v\nwant: %s", prefix, got, want)
				}
			}
		})
	})

	t.Run("short_lived_idle_process_writes_start_and_last_before_first_minute", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var clockMu sync.Mutex
			now := time.UnixMilli(1_788_307_140_000).UTC()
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

			upstream, err := url.Parse("http://python.internal")
			if err != nil {
				t.Fatal(err)
			}
			logs := &logLines{}
			e, err := New(Config{
				Token:       token,
				Upstream:    upstream,
				Boots:       &boots{},
				Clock:       getClock,
				Logf:        logs.logf,
				ShadowEvery: time.Minute,
			})
			if err != nil {
				t.Fatal(err)
			}

			setClock(time.UnixMilli(1_788_307_140_100).UTC())
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				e.Run(runCtx)
				close(runDone)
			}()

			synctest.Wait()
			time.Sleep(5 * time.Second)
			cancelRun()
			<-runDone
			setClock(time.UnixMilli(1_788_307_145_100).UTC())
			e.FlushPasses()

			for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				wantStart := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
					prefix, e.process, zeroTotals)
				wantLast := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=1 at_ms=1788307145100 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 2 || got[0] != wantStart || got[1] != wantLast {
					t.Fatalf("short-lived idle %q:\n got: %v\nwant: [%s %s]", prefix, got, wantStart, wantLast)
				}
			}
		})
	})

	t.Run("pass_before_run_still_writes_all_zero_start_line_before_later_snapshot", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var clockMu sync.Mutex
			now := time.UnixMilli(1_788_307_140_000).UTC()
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

			upstream, err := url.Parse("http://python.internal")
			if err != nil {
				t.Fatal(err)
			}
			logs := &logLines{}
			e, err := New(Config{
				Token:    token,
				Upstream: upstream,
				Boots:    &boots{},
				Clock:    getClock,
				Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
					return nil, errors.New("connection refused")
				}),
				Logf:        logs.logf,
				ShadowEvery: time.Minute,
			})
			if err != nil {
				t.Fatal(err)
			}

			// Complete a refused settle pass before Run starts.
			setClock(time.UnixMilli(1_788_307_140_200).UTC())
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, strings.NewReader(`{}`))
			req.Header.Set(TokenHeader, token)
			rec := httptest.NewRecorder()
			e.ServeHTTP(rec, req)
			if rec.Code != http.StatusBadGateway {
				t.Fatalf("status = %d, want 502", rec.Code)
			}
			if c := e.SettlePassCounts(); c.Passes != 1 || c.Cut != 1 || c.Status["none"] != 1 {
				t.Fatalf("settle counts before Run = %+v, want passes=1 cut=1 status[none]=1", c)
			}

			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				e.Run(runCtx)
				close(runDone)
			}()
			t.Cleanup(func() {
				cancelRun()
				<-runDone
				e.FlushPasses()
			})
			synctest.Wait()

			// The first line on every timer must still be the all-zero start line.
			for _, prefix := range []string{settleTotalPrefix, totalPrefix, heartbeatTotalPrefix} {
				got := logs.with(prefix)
				wantStart := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
					prefix, e.process, zeroTotals)
				if len(got) != 1 || got[0] != wantStart {
					t.Fatalf("start line after early settle %q:\n got: %v\nwant: [%s]", prefix, got, wantStart)
				}
			}

			cancelRun()
			<-runDone
			setClock(time.UnixMilli(1_788_307_145_000).UTC())
			e.FlushPasses()

			settleLines := logs.with(settleTotalPrefix)
			if len(settleLines) != 2 || !strings.Contains(settleLines[0], `"passes":0`) ||
				!strings.Contains(settleLines[1], " last=1 ") || !strings.Contains(settleLines[1], `"passes":1`) {
				t.Fatalf("settle lines = %v, want all-zero start line then last=1 with passes=1", settleLines)
			}
		})
	})

	t.Run("cancelled_run_and_direct_flush_both_emit_all_zero_start_line_first", func(t *testing.T) {
		for _, runCancelled := range []bool{true, false} {
			name := "direct_flush_without_run"
			if runCancelled {
				name = "run_called_with_cancelled_context"
			}
			t.Run(name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					created := time.UnixMilli(1_788_307_140_000).UTC()
					now := created
					upstream, err := url.Parse("http://python.internal")
					if err != nil {
						t.Fatal(err)
					}
					logs := &logLines{}
					e, err := New(Config{
						Token:       token,
						Upstream:    upstream,
						Boots:       &boots{},
						Clock:       func() time.Time { return now },
						Logf:        logs.logf,
						ShadowEvery: time.Minute,
					})
					if err != nil {
						t.Fatal(err)
					}

					if runCancelled {
						ctx, cancel := context.WithCancel(context.Background())
						cancel()
						e.Run(ctx)
						select {
						case <-e.PassTotalsStarted():
						default:
							t.Fatal("PassTotalsStarted was not closed after cancelled Run")
						}
						for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
							got := logs.with(prefix)
							wantStart := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
								prefix, e.process, zeroTotals)
							if len(got) != 1 || got[0] != wantStart {
								t.Fatalf("cancelled Run %q:\n got: %v\nwant: [%s]", prefix, got, wantStart)
							}
						}
					}

					now = time.UnixMilli(1_788_307_141_000).UTC()
					e.FlushPasses()
					for _, prefix := range []string{totalPrefix, settleTotalPrefix, heartbeatTotalPrefix} {
						got := logs.with(prefix)
						wantStart := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=0 at_ms=1788307140000 totals=%s",
							prefix, e.process, zeroTotals)
						wantLast := fmt.Sprintf("%sprocess=%s started_ms=1788307140000 last=1 at_ms=1788307141000 totals=%s",
							prefix, e.process, zeroTotals)
						if len(got) != 2 || got[0] != wantStart || got[1] != wantLast {
							t.Fatalf("after FlushPasses %q:\n got: %v\nwant: [%s %s]", prefix, got, wantStart, wantLast)
						}
					}
				})
			})
		}
	})
}

// finishCheckContext calls onErr after the pass reads the caller's state
// from it once ready: a read made without the pass's lock, as every read of
// the caller's state is (a connection write polls the request's Done under
// the lock, and never reads its Err). The state is read before onErr runs, so
// a cancellation onErr allows does not change it.
type finishCheckContext struct {
	context.Context
	ready *atomic.Bool
	pass  *atomic.Pointer[passTrace]
	onErr func()
}

func (c finishCheckContext) Err() error {
	if !c.ready.Load() {
		return c.Context.Err()
	}
	p := c.pass.Load()
	if p == nil || !p.mu.TryLock() {
		return c.Context.Err()
	}
	p.mu.Unlock()
	err := c.Context.Err()
	if c.onErr != nil {
		c.onErr()
	}
	return err
}

func TestPassEndAndCountAreAtomicWithTotalsSnapshot(t *testing.T) {
	startedAt := time.UnixMilli(1_788_307_140_000).UTC()
	beforeBoundary := time.UnixMilli(1_788_307_199_990).UTC()
	afterBoundary := time.UnixMilli(1_788_307_200_010).UTC()
	afterSnapshot := time.UnixMilli(1_788_307_200_020).UTC()

	timers := []struct {
		name        string
		path        string
		totalPrefix string
		timer       func(*Edge) *passTimer
	}{
		{"authorize", authorizePath, totalPrefix, func(e *Edge) *passTimer { return e.passes }},
		{"settle", settlePath, settleTotalPrefix, func(e *Edge) *passTimer { return e.settlePasses }},
		{"heartbeat", heartbeatPath, heartbeatTotalPrefix, func(e *Edge) *passTimer { return e.heartbeatPasses }},
	}

	parseTotals := func(t *testing.T, line string) (atMS, passes int64) {
		t.Helper()
		f := fields(t, line)
		var err error
		atMS, err = strconv.ParseInt(f["at_ms"], 10, 64)
		if err != nil {
			t.Fatalf("parse at_ms from %q: %v", line, err)
		}
		var parsed struct {
			Passes int64 `json:"passes"`
		}
		if err := json.Unmarshal([]byte(f["totals"]), &parsed); err != nil {
			t.Fatalf("parse totals from %q: %v", line, err)
		}
		return atMS, parsed.Passes
	}

	for i, spec := range timers {
		t.Run(spec.name+"/snapshot_first_has_time_at_or_before_pass_done", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(10490+i*2, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				tr := NewTransport(upPipe.dial)
				t.Cleanup(tr.CloseIdleConnections)

				var clockMu sync.Mutex
				now := startedAt
				setClock := func(ts time.Time) {
					clockMu.Lock()
					now = ts
					clockMu.Unlock()
				}
				var holdSnap atomic.Bool
				snapInClock := make(chan struct{})
				var snapOnce sync.Once
				releaseSnap := make(chan struct{})
				unblockSnap := sync.OnceFunc(func() { close(releaseSnap) })

				clock := func() time.Time {
					if holdSnap.CompareAndSwap(true, false) {
						snapOnce.Do(func() { close(snapInClock) })
						<-releaseSnap
						clockMu.Lock()
						at := now
						now = afterSnapshot
						clockMu.Unlock()
						return at
					}
					clockMu.Lock()
					defer clockMu.Unlock()
					return now
				}

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Clock:     clock,
					Transport: tr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				t.Cleanup(unblockSnap)

				var captured atomic.Pointer[passTrace]
				baseTr := e.proxy.Transport
				e.proxy.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
					if p, ok := r.Context().Value(passKey{}).(*passTrace); ok {
						captured.Store(p)
					}
					return baseTr.RoundTrip(r)
				})

				pt := spec.timer(e)
				setClock(beforeBoundary)
				holdSnap.Store(true)
				snapDone := make(chan struct{})
				go func() {
					defer close(snapDone)
					pt.flushTotals(false)
				}()
				<-snapInClock

				var responseWritten atomic.Bool
				outcomeKnown := make(chan struct{})
				var outcomeOnce sync.Once
				reqCtx := finishCheckContext{
					Context: context.WithValue(context.Background(), http.ServerContextKey, &http.Server{}),
					ready:   &responseWritten,
					pass:    &captured,
					onErr:   func() { outcomeOnce.Do(func() { close(outcomeKnown) }) },
				}
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).WithContext(reqCtx)
				req.Header.Set(TokenHeader, token)
				sw := &signalResponseWriter{
					ResponseRecorder: httptest.NewRecorder(),
					onWrite:          func() { responseWritten.Store(true) },
				}

				served := make(chan struct{})
				go func() {
					defer close(served)
					e.ServeHTTP(sw, req)
				}()

				<-outcomeKnown
				p := captured.Load()
				if p == nil {
					t.Fatal("pass trace was not captured")
				}
				// The caller's state is read; the pass's end waits on the snapshot.
				p.mu.Lock()
				_ = p.ended
				p.mu.Unlock()

				setClock(afterBoundary)
				unblockSnap()
				<-snapDone
				<-served

				p.mu.Lock()
				done := p.ended
				p.mu.Unlock()
				if done.IsZero() {
					t.Fatal("pass ended time was zero after ServeHTTP returned")
				}

				totals := logs.with(spec.totalPrefix)
				if len(totals) != 2 {
					t.Fatalf("totals lines = %v, want start and periodic snapshot", totals)
				}
				snapAtMS, snapPasses := parseTotals(t, totals[1])
				if snapAtMS != afterBoundary.UnixMilli() {
					t.Fatalf("snapshot at_ms = %d, want %d", snapAtMS, afterBoundary.UnixMilli())
				}
				if snapPasses == 0 && (done.UnixMilli() < snapAtMS || done.Before(afterBoundary)) {
					t.Fatalf("snapshot at %d missed pass with done=%d (%s)", snapAtMS, done.UnixMilli(), done)
				}

				e.FlushPasses()
				totals = logs.with(spec.totalPrefix)
				if len(totals) != 3 {
					t.Fatalf("totals after flush = %v, want 3 lines", totals)
				}
				_, lastPasses := parseTotals(t, totals[2])
				if lastPasses != 1 {
					t.Fatalf("last=1 passes = %d, want 1", lastPasses)
				}
			})
		})

		t.Run(spec.name+"/pass_ending_before_snapshot_time_is_counted_in_snapshot", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(10491+i*2, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				tr := NewTransport(upPipe.dial)
				t.Cleanup(tr.CloseIdleConnections)

				var clockMu sync.Mutex
				now := startedAt
				setClock := func(ts time.Time) {
					clockMu.Lock()
					now = ts
					clockMu.Unlock()
				}
				var responseWritten atomic.Bool
				var outcomeKnown atomic.Bool
				var doneIntercepted atomic.Bool
				var captured atomic.Pointer[passTrace]
				var pt *passTimer
				snapDone := make(chan struct{})

				clock := func() time.Time {
					if responseWritten.Load() && outcomeKnown.Load() {
						if p := captured.Load(); p != nil {
							if !p.mu.TryLock() {
								if doneIntercepted.CompareAndSwap(false, true) {
									clockMu.Lock()
									doneAt := now
									now = afterBoundary
									clockMu.Unlock()
									if pt.mu.TryLock() {
										// Without holding pt.mu while taking done, a snapshot can
										// run in the gap between taking done and counting.
										pt.mu.Unlock()
										pt.flushTotals(false)
										close(snapDone)
									} else {
										go func() {
											defer close(snapDone)
											pt.flushTotals(false)
										}()
									}
									return doneAt
								}
							} else {
								p.mu.Unlock()
							}
						}
					}
					clockMu.Lock()
					defer clockMu.Unlock()
					return now
				}

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Clock:     clock,
					Transport: tr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)

				baseTr := e.proxy.Transport
				e.proxy.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
					if p, ok := r.Context().Value(passKey{}).(*passTrace); ok {
						captured.Store(p)
					}
					return baseTr.RoundTrip(r)
				})

				pt = spec.timer(e)
				setClock(beforeBoundary)

				reqCtx := finishCheckContext{
					Context: context.WithValue(context.Background(), http.ServerContextKey, &http.Server{}),
					ready:   &responseWritten,
					pass:    &captured,
					onErr:   func() { outcomeKnown.Store(true) },
				}
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).WithContext(reqCtx)
				req.Header.Set(TokenHeader, token)
				sw := &signalResponseWriter{
					ResponseRecorder: httptest.NewRecorder(),
					onWrite:          func() { responseWritten.Store(true) },
				}

				e.ServeHTTP(sw, req)
				if !doneIntercepted.Load() {
					t.Fatal("pass end time did not read the timer's clock under pass.mu")
				}
				<-snapDone

				p := captured.Load()
				if p == nil {
					t.Fatal("pass trace was not captured")
				}
				p.mu.Lock()
				done := p.ended
				p.mu.Unlock()
				if !done.Equal(beforeBoundary) {
					t.Fatalf("pass done = %s, want %s", done, beforeBoundary)
				}

				totals := logs.with(spec.totalPrefix)
				if len(totals) != 2 {
					t.Fatalf("totals lines = %v, want start and periodic snapshot", totals)
				}
				snapAtMS, snapPasses := parseTotals(t, totals[1])
				if snapAtMS != afterBoundary.UnixMilli() {
					t.Fatalf("snapshot at_ms = %d, want %d", snapAtMS, afterBoundary.UnixMilli())
				}
				if snapPasses != 1 {
					t.Fatalf("snapshot at %d missed pass with done=%d (%s): passes=%d",
						snapAtMS, done.UnixMilli(), done, snapPasses)
				}
			})
		})
	}
}

type failAfterWriteConn struct {
	net.Conn
	limit   int64
	mu      sync.Mutex
	written int64
	failed  bool
}

func (c *failAfterWriteConn) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.failed {
		return 0, errors.New("upstream write failed")
	}
	if c.written >= c.limit {
		c.failed = true
		_ = c.Conn.Close()
		return 0, errors.New("upstream write failed")
	}
	rem := c.limit - c.written
	if int64(len(p)) > rem {
		n, err := c.Conn.Write(p[:rem])
		c.written += int64(n)
		c.failed = true
		_ = c.Conn.Close()
		if err != nil {
			return n, err
		}
		return n, errors.New("upstream write failed")
	}
	n, err := c.Conn.Write(p)
	c.written += int64(n)
	return n, err
}

func (c *failAfterWriteConn) totalWritten() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.written
}

type delayedTailReader struct {
	head     []byte
	tail     []byte
	delay    time.Duration
	sentHead bool
	sentTail bool
}

func (r *delayedTailReader) Read(p []byte) (int, error) {
	if !r.sentHead {
		n := copy(p, r.head)
		r.head = r.head[n:]
		if len(r.head) == 0 {
			r.sentHead = true
		}
		return n, nil
	}
	if !r.sentTail {
		if r.delay > 0 {
			time.Sleep(r.delay)
		}
		n := copy(p, r.tail)
		r.tail = r.tail[n:]
		if len(r.tail) == 0 {
			r.sentTail = true
			return n, io.EOF
		}
		return n, nil
	}
	return 0, io.EOF
}

type gatedBody struct {
	release <-chan struct{}
	r       *strings.Reader
}

func (b *gatedBody) Read(p []byte) (int, error) {
	<-b.release
	return b.r.Read(p)
}

func (b *gatedBody) Close() error { return nil }

// TestPassConnectionReuseMatchesMain checks that timed HTTP/1 passes match
// main's connection reuse and 100 Continue behavior across every body drain
// case, and that an early answer before the caller's body ends charges the
// server's wait for the rest of the body to added. The untimed forward path
// (/internal/gateway/other with the token, where pass is nil and forward
// calls e.proxy.ServeHTTP directly with no response or timedBody wrapper)
// is used as the oracle for main's forward path.
func TestPassConnectionReuseMatchesMain(t *testing.T) {
	type outcome struct {
		status1    int
		resp1Close bool
		// n100 is how many 100 Continue answers the caller received. On main
		// the server's automatic 100 (written at the first read of the
		// caller's body) races the proxy forwarding Python's own, and whichever
		// is first decides whether the other is also sent, so main itself
		// answers with one or two.
		n100      int32
		status2   int
		reused    bool
		counts    PassCounts
		slowLines []string
	}
	type caseSpec struct {
		name       string
		wantReused bool
		wantGot100 bool
		wantStatus int
		makeReq1   func(targetURL string) *http.Request
		setup      func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (tr http.RoundTripper, onHeaders func(), after func(t *testing.T))
		checkTimed func(t *testing.T, got outcome)
	}

	runMode := func(t *testing.T, portBase int, path string, tc caseSpec) outcome {
		t.Helper()
		var out outcome
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(portBase, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}

			var reqNum atomic.Int32
			tr, onHeaders, after := tc.setup(t, upPipe, &reqNum)
			if httpTr, ok := tr.(*http.Transport); ok {
				t.Cleanup(httpTr.CloseIdleConnections)
			}

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			srv, edgePipe := newPipeServer(portBase+1, false, nil, e)
			t.Cleanup(srv.Close)

			clientTr := &http.Transport{
				DisableCompression:    true,
				DialContext:           edgePipe.dial,
				ExpectContinueTimeout: 10 * time.Second,
			}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			var n100 atomic.Int32
			req1 := tc.makeReq1(srv.URL + path)
			req1.Header.Set(TokenHeader, token)
			req1 = req1.WithContext(httptrace.WithClientTrace(req1.Context(), &httptrace.ClientTrace{
				// Got1xxResponse sees a 100 the request did not ask for, which
				// Got100Continue does not.
				Got1xxResponse: func(code int, _ textproto.MIMEHeader) error {
					if code == http.StatusContinue {
						n100.Add(1)
					}
					return nil
				},
			}))
			reqNum.Store(1)
			resp1, err := client.Do(req1)
			if err != nil {
				t.Fatalf("request 1 failed: %v", err)
			}
			if onHeaders != nil {
				onHeaders()
			}
			_, _ = io.ReadAll(resp1.Body)
			_ = resp1.Body.Close()
			if after != nil {
				after(t)
			}

			var reused atomic.Bool
			var sawConn atomic.Bool
			req2, err := http.NewRequest(http.MethodPost, srv.URL+path, strings.NewReader(`{"ok":2}`))
			if err != nil {
				t.Fatal(err)
			}
			req2.Header.Set(TokenHeader, token)
			req2 = req2.WithContext(httptrace.WithClientTrace(req2.Context(), &httptrace.ClientTrace{
				GotConn: func(info httptrace.GotConnInfo) {
					sawConn.Store(true)
					reused.Store(info.Reused)
				},
			}))
			reqNum.Store(2)
			resp2, err := client.Do(req2)
			if err != nil {
				t.Fatalf("request 2 failed: %v", err)
			}
			_, _ = io.ReadAll(resp2.Body)
			_ = resp2.Body.Close()
			if !sawConn.Load() {
				t.Fatal("second request did not report GotConn")
			}

			synctest.Wait()
			e.FlushPasses()
			out = outcome{
				status1:    resp1.StatusCode,
				resp1Close: resp1.Close,
				n100:       n100.Load(),
				status2:    resp2.StatusCode,
				reused:     reused.Load(),
				counts:     e.SettlePassCounts(),
				slowLines:  logs.with(settleSlowPrefix),
			}
		})
		return out
	}

	payload64K := bytes.Repeat([]byte("a"), 64<<10)
	payload300K := bytes.Repeat([]byte("b"), 300<<10)
	payload256K := bytes.Repeat([]byte("c"), 256<<10) // net/http's maxPostHandlerReadBytes

	cases := []caseSpec{
		{
			name:       "refused_dial_with_whole_body_sent",
			wantReused: true,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, strings.NewReader(`{"settle":1}`))
				if err != nil {
					t.Fatal(err)
				}
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if reqNum.Load() == 1 {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				}), nil, nil
			},
			checkTimed: func(t *testing.T, got outcome) {
				if got.counts.Passes != 2 || got.counts.Cut != 1 || got.counts.Status["none"] != 1 || got.counts.Status["200"] != 1 {
					t.Fatalf("timed counts = %+v, want passes=2 cut=1 status none=1 200=1", got.counts)
				}
			},
		},
		{
			name:       "64KiB_body_upstream_write_fails_after_partial_write",
			wantReused: true,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, bytes.NewReader(payload64K))
				if err != nil {
					t.Fatal(err)
				}
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				var wrapped atomic.Pointer[failAfterWriteConn]
				tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					c, err := upPipe.dial(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					if reqNum.Load() == 1 {
						fc := &failAfterWriteConn{Conn: c, limit: 32 << 10}
						wrapped.Store(fc)
						return fc, nil
					}
					return c, nil
				})
				return tr, nil, func(t *testing.T) {
					fc := wrapped.Load()
					if fc == nil {
						t.Fatal("upstream connection was not wrapped for partial write failure")
					}
					w := fc.totalWritten()
					if w < 32<<10 || w >= int64(len(payload64K)) {
						t.Fatalf("upstream wrote %d bytes before failing, want between 32 KiB and 64 KiB", w)
					}
				}
			},
			checkTimed: func(t *testing.T, got outcome) {
				if got.counts.Passes != 2 || got.counts.Cut != 1 || got.counts.Status["none"] != 1 || got.counts.Status["200"] != 1 {
					t.Fatalf("timed counts = %+v, want passes=2 cut=1 status none=1 200=1", got.counts)
				}
			},
		},
		{
			name:       "python_answers_before_body_read_with_late_last_byte",
			wantReused: true,
			wantGot100: false,
			wantStatus: http.StatusServiceUnavailable,
			makeReq1: func(targetURL string) *http.Request {
				body := &delayedTailReader{
					head:  []byte(`{"settle":`),
					tail:  []byte(`1}`),
					delay: 1500 * time.Millisecond,
				}
				req, err := http.NewRequest(http.MethodPost, targetURL, body)
				if err != nil {
					t.Fatal(err)
				}
				req.ContentLength = int64(len(body.head) + len(body.tail))
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				baseTr := NewTransport(upPipe.dial)
				t.Cleanup(baseTr.CloseIdleConnections)
				releaseBody := make(chan struct{})
				unblockBody := sync.OnceFunc(func() { close(releaseBody) })
				t.Cleanup(unblockBody)
				return roundTripFunc(func(r *http.Request) (*http.Response, error) {
					if reqNum.Load() == 1 {
						if trace := httptrace.ContextClientTrace(r.Context()); trace != nil {
							if trace.GotConn != nil {
								trace.GotConn(httptrace.GotConnInfo{})
							}
							if trace.WroteRequest != nil {
								trace.WroteRequest(httptrace.WroteRequestInfo{})
							}
						}
						msg := `{"error":"busy"}`
						return &http.Response{
							StatusCode:    http.StatusServiceUnavailable,
							ProtoMajor:    1,
							ProtoMinor:    1,
							Header:        http.Header{"Content-Type": []string{"application/json"}},
							ContentLength: int64(len(msg)),
							Body:          &gatedBody{release: releaseBody, r: strings.NewReader(msg)},
							Request:       r,
						}, nil
					}
					return baseTr.RoundTrip(r)
				}), unblockBody, nil
			},
			checkTimed: func(t *testing.T, got outcome) {
				// Go's server reads the rest of the caller's body before the
				// answer's headers, outside the timed body, on main as here,
				// so the 1.5 s the caller held back its last byte counts as
				// added (edge.go, callerBody). It can only fail the gate.
				if got.counts.Passes != 2 || got.counts.Added["gt_1s"] != 1 || got.counts.Added["le_5ms"] != 1 ||
					got.counts.Status["503"] != 1 || got.counts.Status["200"] != 1 {
					t.Fatalf("timed counts = %+v, want passes=2 added[gt_1s]=1 le_5ms=1 status 503=1 200=1", got.counts)
				}
				if len(got.slowLines) != 2 {
					t.Fatalf("slow lines = %v, want 2", got.slowLines)
				}
				f := fields(t, got.slowLines[0])
				if f["status"] != "503" || ms(t, f, "total_ms") != 1500 || ms(t, f, "python_ms") != 0 {
					t.Fatalf("first pass slow line = %v, want status=503 total_ms=1500 python_ms=0", f)
				}
			},
		},
		{
			name:       "body_over_256KiB_declared_length",
			wantReused: false,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, bytes.NewReader(payload300K))
				if err != nil {
					t.Fatal(err)
				}
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if reqNum.Load() == 1 {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				}), nil, nil
			},
		},
		{
			name:       "body_exact_256KiB_declared_length",
			wantReused: false,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, bytes.NewReader(payload256K))
				if err != nil {
					t.Fatal(err)
				}
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if reqNum.Load() == 1 {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				}), nil, nil
			},
		},
		{
			name:       "body_over_256KiB_chunked",
			wantReused: false,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, io.NopCloser(bytes.NewReader(payload300K)))
				if err != nil {
					t.Fatal(err)
				}
				req.ContentLength = -1
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if reqNum.Load() == 1 {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				}), nil, nil
			},
		},
		{
			name:       "expect_100_continue_unread_refused_dial",
			wantReused: false,
			wantGot100: false,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, strings.NewReader(strings.Repeat("x", 64)))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set("Expect", "100-continue")
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					if reqNum.Load() == 1 {
						return nil, errors.New("connection refused")
					}
					return upPipe.dial(ctx, network, addr)
				}), nil, nil
			},
		},
		{
			name:       "expect_100_continue_partial_write_failure",
			wantReused: false,
			wantGot100: true,
			wantStatus: http.StatusBadGateway,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, bytes.NewReader(payload64K))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set("Expect", "100-continue")
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, reqNum *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					c, err := upPipe.dial(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					if reqNum.Load() == 1 {
						return &failAfterWriteConn{Conn: c, limit: 32 << 10}, nil
					}
					return c, nil
				}), nil, nil
			},
		},
		{
			name:       "expect_100_continue_complete_body_read",
			wantReused: true,
			wantGot100: true,
			wantStatus: http.StatusOK,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, strings.NewReader(strings.Repeat("y", 64)))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set("Expect", "100-continue")
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, _ *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(upPipe.dial), nil, nil
			},
		},
		{
			name:       "ordinary_settle",
			wantReused: true,
			wantGot100: false,
			wantStatus: http.StatusOK,
			makeReq1: func(targetURL string) *http.Request {
				req, err := http.NewRequest(http.MethodPost, targetURL, strings.NewReader(`{"settle":1}`))
				if err != nil {
					t.Fatal(err)
				}
				return req
			},
			setup: func(t *testing.T, upPipe *pipeListener, _ *atomic.Int32) (http.RoundTripper, func(), func(t *testing.T)) {
				return NewTransport(upPipe.dial), nil, nil
			},
			checkTimed: func(t *testing.T, got outcome) {
				if got.counts.Passes != 2 || got.counts.Cut != 0 || got.counts.Status["200"] != 2 {
					t.Fatalf("timed counts = %+v, want passes=2 cut=0 status 200=2", got.counts)
				}
			},
		},
	}

	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			untimed := runMode(t, 10500+i*4, "/internal/gateway/other", tc)
			timed := runMode(t, 10500+i*4+2, settlePath, tc)

			if untimed.status1 != tc.wantStatus || untimed.status2 != http.StatusOK {
				t.Fatalf("untimed statuses = (%d, %d), want (%d, 200)", untimed.status1, untimed.status2, tc.wantStatus)
			}
			// Main sends one or two 100s when the caller should get one, and
			// none otherwise; the timed run must stay in the same range.
			ok100 := func(n int32) bool {
				if tc.wantGot100 {
					return n == 1 || n == 2
				}
				return n == 0
			}
			if untimed.reused != tc.wantReused || !ok100(untimed.n100) {
				t.Fatalf("untimed oracle reused=%v 100s=%d, want reused=%v got100=%v",
					untimed.reused, untimed.n100, tc.wantReused, tc.wantGot100)
			}
			if timed.status1 != untimed.status1 || timed.status2 != untimed.status2 ||
				timed.resp1Close != untimed.resp1Close || timed.reused != untimed.reused || !ok100(timed.n100) {
				t.Fatalf("timed diverged from main oracle:\n timed:   status=(%d,%d) close=%v reused=%v 100s=%d\n untimed: status=(%d,%d) close=%v reused=%v 100s=%d",
					timed.status1, timed.status2, timed.resp1Close, timed.reused, timed.n100,
					untimed.status1, untimed.status2, untimed.resp1Close, untimed.reused, untimed.n100)
			}
			if tc.checkTimed != nil {
				tc.checkTimed(t, timed)
			}
		})
	}
}

type countingBody struct {
	reads  atomic.Int32
	closed atomic.Bool
	data   []byte
	err    error
}

func (b *countingBody) Read(p []byte) (int, error) {
	b.reads.Add(1)
	if b.closed.Load() {
		return 0, http.ErrBodyReadAfterClose
	}
	if len(b.data) > 0 {
		n := copy(p, b.data)
		b.data = b.data[n:]
		return n, nil
	}
	if b.err != nil {
		return 0, b.err
	}
	return 0, io.EOF
}

func (b *countingBody) Close() error {
	b.closed.Store(true)
	return nil
}

type hookResponseWriter struct {
	*httptest.ResponseRecorder
	onWriteHeader func(code int)
	onWrite       func()
	flushErr      error
}

func (w *hookResponseWriter) WriteHeader(code int) {
	if w.onWriteHeader != nil {
		w.onWriteHeader(code)
	}
	w.ResponseRecorder.WriteHeader(code)
}

func (w *hookResponseWriter) Write(p []byte) (int, error) {
	if w.onWrite != nil {
		w.onWrite()
	}
	return w.ResponseRecorder.Write(p)
}

func (w *hookResponseWriter) FlushError() error {
	return w.flushErr
}

type hookBody struct {
	io.ReadCloser
	onAfterRead func(n int, err error)
}

func (b *hookBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if b.onAfterRead != nil {
		b.onAfterRead(n, err)
	}
	return n, err
}

type cancelBeforeErrBody struct {
	first      []byte
	sent       bool
	singleRead bool
	cancel     context.CancelFunc
	err        error
}

func (b *cancelBeforeErrBody) Read(p []byte) (int, error) {
	if b.singleRead {
		if b.cancel != nil {
			b.cancel()
		}
		return copy(p, b.first), b.err
	}
	if !b.sent {
		b.sent = true
		n := copy(p, b.first)
		return n, nil
	}
	if b.cancel != nil {
		b.cancel()
	}
	return 0, b.err
}

func (b *cancelBeforeErrBody) Close() error { return nil }

func TestCallerStateReadWhenOutcomeFirstKnown(t *testing.T) {
	type timerSpec struct {
		name        string
		path        string
		slowPrefix  string
		totalPrefix string
		timer       func(*Edge) *passTimer
		counts      func(*Edge) PassCounts
	}
	timers := []timerSpec{
		{"authorize", authorizePath, slowPrefix, totalPrefix,
			func(e *Edge) *passTimer { return e.passes }, (*Edge).PassCounts},
		{"settle", settlePath, settleSlowPrefix, settleTotalPrefix,
			func(e *Edge) *passTimer { return e.settlePasses }, (*Edge).SettlePassCounts},
		{"heartbeat", heartbeatPath, heartbeatSlowPrefix, heartbeatTotalPrefix,
			func(e *Edge) *passTimer { return e.heartbeatPasses }, (*Edge).HeartbeatPassCounts},
	}

	target, err := url.Parse("http://python.internal")
	if err != nil {
		t.Fatal(err)
	}

	for _, spec := range timers {
		t.Run(spec.name+"/roundtrip_error_cancel_after_outcome_before_502_gives_cut", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				logs := &logLines{}
				e, err := New(Config{
					Token:    token,
					Upstream: target,
					Boots:    &boots{},
					Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
						return nil, errors.New("dial refused")
					}),
					Logf: logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				spec.timer(e).slow = -1

				reqCtx, cancelReq := context.WithCancel(context.Background())
				defer cancelReq()
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).
					WithContext(context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}))
				req.Header.Set(TokenHeader, token)

				// Cancel the caller context right before the local 502 is
				// written, after RoundTrip has already failed.
				var cancelledBefore502 atomic.Bool
				hw := &hookResponseWriter{
					ResponseRecorder: httptest.NewRecorder(),
					onWriteHeader: func(code int) {
						if code == http.StatusBadGateway {
							cancelReq()
							cancelledBefore502.Store(true)
						}
					},
				}

				e.ServeHTTP(hw, req)
				if !cancelledBefore502.Load() {
					t.Fatal("502 header hook did not run")
				}
				if reqCtx.Err() == nil {
					t.Fatal("caller context was not cancelled before 502 write")
				}
				if hw.Code != http.StatusBadGateway {
					t.Fatalf("status = %d, want 502", hw.Code)
				}
				synctest.Wait()
				e.FlushPasses()

				c := spec.counts(e)
				if c.Passes != 1 || c.Aborted != 0 || c.Cut != 1 || c.Status["none"] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=0 cut=1 status[none]=1", c)
				}
				slowLines := logs.with(spec.slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["status"] != "unreached" ||
					fields(t, slowLines[0])["cut"] != "true" {
					t.Fatalf("slow lines = %v, want status=unreached cut=true", slowLines)
				}
				totals := logs.with(spec.totalPrefix)
				if len(totals) != 2 || !strings.Contains(totals[1], `"aborted":0,"cut":1,`) ||
					!strings.Contains(totals[1], `"status":{"none":1}}`) {
					t.Fatalf("totals = %v, want cut=1 status none=1", totals)
				}
			})
		})

		t.Run(spec.name+"/roundtrip_error_cancel_before_outcome_gives_no_cut", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				reqCtx, cancelReq := context.WithCancel(context.Background())
				defer cancelReq()

				logs := &logLines{}
				e, err := New(Config{
					Token:    token,
					Upstream: target,
					Boots:    &boots{},
					Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
						cancelReq()
						return nil, errors.New("dial refused")
					}),
					Logf: logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				spec.timer(e).slow = -1

				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+spec.path, http.NoBody).
					WithContext(context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}))
				req.Header.Set(TokenHeader, token)

				rec := httptest.NewRecorder()
				e.ServeHTTP(rec, req)
				if rec.Code != http.StatusBadGateway {
					t.Fatalf("status = %d, want 502", rec.Code)
				}
				synctest.Wait()
				e.FlushPasses()

				c := spec.counts(e)
				if c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 || c.Status["none"] != 1 {
					t.Fatalf("counts = %+v, want passes=1 aborted=0 cut=0 status[none]=1", c)
				}
				slowLines := logs.with(spec.slowPrefix)
				if len(slowLines) != 1 || fields(t, slowLines[0])["cut"] != "false" {
					t.Fatalf("slow lines = %v, want cut=false", slowLines)
				}
			})
		})
	}

	t.Run("response_body_read_error_cancel_after_failure_gives_cut", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			logs := &logLines{}
			e, err := New(Config{
				Token:    token,
				Upstream: target,
				Boots:    &boots{},
				Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					return &http.Response{
						StatusCode:    http.StatusOK,
						ProtoMajor:    1,
						ProtoMinor:    1,
						Header:        http.Header{"Content-Type": []string{"application/json"}},
						ContentLength: 100,
						Body:          &cancelBeforeErrBody{first: []byte(`{"ok":`), err: io.ErrUnexpectedEOF},
						Request:       r,
					}, nil
				}),
				Logf: logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			reqCtx, cancelReq := context.WithCancel(context.Background())
			defer cancelReq()

			// Wrap outside passResponseBody so we cancel right after
			// passResponseBody sees the read error and before finish runs.
			var cancelledAfterReadErr atomic.Bool
			origModify := e.proxy.ModifyResponse
			e.proxy.ModifyResponse = func(resp *http.Response) error {
				if err := origModify(resp); err != nil {
					return err
				}
				resp.Body = &hookBody{
					ReadCloser: resp.Body,
					onAfterRead: func(_ int, err error) {
						if err != nil && err != io.EOF {
							cancelReq()
							cancelledAfterReadErr.Store(true)
						}
					},
				}
				return nil
			}

			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, http.NoBody).
				WithContext(context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}))
			req.Header.Set(TokenHeader, token)

			var gotPanic any
			func() {
				defer func() { gotPanic = recover() }()
				e.ServeHTTP(httptest.NewRecorder(), req)
			}()
			if gotPanic != http.ErrAbortHandler {
				t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
			}
			if !cancelledAfterReadErr.Load() {
				t.Fatal("after-read hook did not cancel after response body read error")
			}
			synctest.Wait()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 || c.Status["200"] != 1 {
				t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=1 status[200]=1", c)
			}
			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 || fields(t, slowLines[0])["aborted"] != "true" ||
				fields(t, slowLines[0])["cut"] != "true" {
				t.Fatalf("slow lines = %v, want aborted=true cut=true", slowLines)
			}
		})
	})

	t.Run("response_body_read_error_cancel_before_failure_gives_no_cut", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			reqCtx, cancelReq := context.WithCancel(context.Background())
			defer cancelReq()

			logs := &logLines{}
			e, err := New(Config{
				Token:    token,
				Upstream: target,
				Boots:    &boots{},
				Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					return &http.Response{
						StatusCode:    http.StatusOK,
						ProtoMajor:    1,
						ProtoMinor:    1,
						Header:        http.Header{"Content-Type": []string{"application/json"}},
						ContentLength: 100,
						Body: &cancelBeforeErrBody{
							first:  []byte(`{"ok":`),
							cancel: cancelReq,
							err:    io.ErrUnexpectedEOF,
						},
						Request: r,
					}, nil
				}),
				Logf: logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+settlePath, http.NoBody).
				WithContext(context.WithValue(reqCtx, http.ServerContextKey, &http.Server{}))
			req.Header.Set(TokenHeader, token)

			var gotPanic any
			func() {
				defer func() { gotPanic = recover() }()
				e.ServeHTTP(httptest.NewRecorder(), req)
			}()
			if gotPanic != http.ErrAbortHandler {
				t.Fatalf("panic = %v, want http.ErrAbortHandler", gotPanic)
			}
			synctest.Wait()
			e.FlushPasses()

			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Aborted != 1 || c.Cut != 0 || c.Status["200"] != 1 {
				t.Fatalf("counts = %+v, want passes=1 aborted=1 cut=0 status[200]=1", c)
			}
			slowLines := logs.with(settleSlowPrefix)
			if len(slowLines) != 1 || fields(t, slowLines[0])["aborted"] != "true" ||
				fields(t, slowLines[0])["cut"] != "false" {
				t.Fatalf("slow lines = %v, want aborted=true cut=false", slowLines)
			}
		})
	})

}

func TestBlocked1xxForwardCountsInAdded(t *testing.T) {
	type timerSpec struct {
		name       string
		path       string
		slowPrefix string
		timer      func(*Edge) *passTimer
		counts     func(*Edge) PassCounts
	}
	timers := []timerSpec{
		{"authorize", authorizePath, slowPrefix, func(e *Edge) *passTimer { return e.passes }, (*Edge).PassCounts},
		{"settle", settlePath, settleSlowPrefix, func(e *Edge) *passTimer { return e.settlePasses }, (*Edge).SettlePassCounts},
		{"heartbeat", heartbeatPath, heartbeatSlowPrefix, func(e *Edge) *passTimer { return e.heartbeatPasses }, (*Edge).HeartbeatPassCounts},
	}

	for i, spec := range timers {
		t.Run(spec.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upPipe := newPipeListener(10600 + i*2)
				t.Cleanup(func() { _ = upPipe.Close() })

				upDone := make(chan error, 1)
				go func() {
					conn, err := upPipe.Accept()
					if err != nil {
						upDone <- err
						return
					}
					defer conn.Close()
					br := bufio.NewReader(conn)
					req, err := http.ReadRequest(br)
					if err != nil {
						upDone <- err
						return
					}
					_, _ = io.Copy(io.Discard, req.Body)
					_ = req.Body.Close()
					// Send 103 and 200 together at once so any delay in the
					// caller reading the 103 holds ReverseProxy inside
					// Got1xxResponse before the transport reads the 200.
					_, err = io.WriteString(conn,
						"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\n\r\n"+
							"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
					upDone <- err
				}()

				target, err := url.Parse("http://" + upPipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				tr := NewTransport(upPipe.dial)
				t.Cleanup(tr.CloseIdleConnections)

				logs := &logLines{}
				e, err := New(Config{
					Token:     token,
					Upstream:  target,
					Boots:     &boots{},
					Transport: tr,
					Logf:      logs.logf,
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				spec.timer(e).slow = -1

				srv, edgePipe := newPipeServer(10600+i*2+1, false, nil, e)
				t.Cleanup(srv.Close)

				rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				defer rawConn.Close()

				reqBytes := "POST " + spec.path + " HTTP/1.1\r\n" +
					"Host: edge.internal\r\n" +
					TokenHeader + ": " + token + "\r\n" +
					"Content-Length: 2\r\n\r\n{}"
				if _, err := io.WriteString(rawConn, reqBytes); err != nil {
					t.Fatal(err)
				}

				// Wait until the edge is durably blocked forwarding the 103
				// to rawConn, then hold the caller's read for 1.2 s.
				synctest.Wait()
				time.Sleep(1200 * time.Millisecond)

				br := bufio.NewReader(rawConn)
				resp103, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read 103 response: %v", err)
				}
				_ = resp103.Body.Close()
				if resp103.StatusCode != http.StatusEarlyHints || resp103.Header.Get("Link") != "</x>; rel=preload" {
					t.Fatalf("103 response = status=%d Link=%q, want 103 and preload link",
						resp103.StatusCode, resp103.Header.Get("Link"))
				}

				resp200, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("read 200 response: %v", err)
				}
				body, err := io.ReadAll(resp200.Body)
				_ = resp200.Body.Close()
				if err != nil {
					t.Fatalf("read 200 body: %v", err)
				}
				if resp200.StatusCode != http.StatusOK || string(body) != `{"ok":true}` {
					t.Fatalf("200 response = status=%d body=%q, want 200 {\"ok\":true}", resp200.StatusCode, body)
				}
				if err := <-upDone; err != nil {
					t.Fatalf("upstream error: %v", err)
				}

				_ = rawConn.Close()
				synctest.Wait()
				e.FlushPasses()

				c := spec.counts(e)
				if c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 ||
					c.Added["gt_1s"] != 1 || c.Added["le_5ms"] != 0 || c.Status["200"] != 1 {
					t.Fatalf("counts = %+v, want passes=1 added[gt_1s]=1 le_5ms=0 status[200]=1", c)
				}
				slowLines := logs.with(spec.slowPrefix)
				if len(slowLines) != 1 {
					t.Fatalf("slow lines = %v, want 1", slowLines)
				}
				f := fields(t, slowLines[0])
				if f["status"] != "200" || f["phase"] != PassPhaseResponse ||
					ms(t, f, "python_ms") != 0 || ms(t, f, "response_ms") != 1200 ||
					ms(t, f, "total_ms") != 1200 || ms(t, f, "body_ms") != 0 {
					t.Fatalf("slow line = %v, want phase=response python_ms=0 response_ms=1200 total_ms=1200 body_ms=0", f)
				}
			})
		})
	}
}

type wrapConnListener struct {
	net.Listener
	wrap func(net.Conn) net.Conn
}

func (l *wrapConnListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return l.wrap(c), nil
}

type captureWriteConn struct {
	net.Conn
	mu  sync.Mutex
	buf bytes.Buffer
}

func (c *captureWriteConn) Write(p []byte) (int, error) {
	c.mu.Lock()
	c.buf.Write(p)
	c.mu.Unlock()
	return c.Conn.Write(p)
}

func (c *captureWriteConn) written() []byte {
	c.mu.Lock()
	defer c.mu.Unlock()
	return bytes.Clone(c.buf.Bytes())
}

type errWriteConn struct {
	net.Conn
	err error
}

func (c *errWriteConn) Write([]byte) (int, error) {
	return 0, c.err
}

// newMainProxy builds the untimed ReverseProxy from main's edge.go
// (FlushInterval -1, DisableCompression true, same Rewrite and Location
// rewrite, no passResponseWriter and no post-proxy flush).
func newMainProxy(upstream *url.URL, tr http.RoundTripper) *httputil.ReverseProxy {
	up := *upstream
	up.Path, up.RawPath = "", ""
	return &httputil.ReverseProxy{
		Transport:     tr,
		FlushInterval: -1,
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(&up)
			r.Out.Host = up.Host
			r.Out.URL.RawQuery = r.In.URL.RawQuery
			r.Out.Header.Del(VerdictHeader)
			r.Out.Header.Set(VerdictHeader, string(Absent))
		},
		ModifyResponse: func(resp *http.Response) error {
			location := resp.Header.Get("Location")
			if location == "" || resp.Request == nil {
				return nil
			}
			target, err := url.Parse(location)
			if err != nil || target.Host != up.Host {
				return nil
			}
			caller, ok := resp.Request.Context().Value(callerKey{}).(callerAuthority)
			if !ok {
				return nil
			}
			target.Scheme, target.Host = caller.scheme, caller.host
			resp.Header.Set("Location", target.String())
			return nil
		},
	}
}

func TestEmptyAnswerHeaderWriteIsMains(t *testing.T) {
	type emptyCase struct {
		name       string
		method     string
		path       string
		wantStatus int
		respond    func(w http.ResponseWriter)
	}
	cases := []emptyCase{
		{
			name:       "204_no_content",
			method:     http.MethodPost,
			path:       settlePath,
			wantStatus: http.StatusNoContent,
			respond: func(w http.ResponseWriter) {
				w.Header().Set("X-Empty", "204")
				w.WriteHeader(http.StatusNoContent)
			},
		},
		{
			name:       "304_not_modified",
			method:     http.MethodPost,
			path:       settlePath,
			wantStatus: http.StatusNotModified,
			respond: func(w http.ResponseWriter) {
				w.Header().Set("ETag", `"v1"`)
				w.WriteHeader(http.StatusNotModified)
			},
		},
		{
			name:       "content_length_0",
			method:     http.MethodPost,
			path:       settlePath,
			wantStatus: http.StatusOK,
			respond: func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "0")
				w.WriteHeader(http.StatusOK)
			},
		},
		{
			name:       "head_with_content_length",
			method:     http.MethodHead,
			path:       authorizePath,
			wantStatus: http.StatusOK,
			respond: func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Length", "42")
				w.WriteHeader(http.StatusOK)
			},
		},
		{
			name:       "head_without_content_length",
			method:     http.MethodHead,
			path:       authorizePath,
			wantStatus: http.StatusOK,
			respond: func(w http.ResponseWriter) {
				w.Header().Set("X-Empty", "head")
				w.WriteHeader(http.StatusOK)
			},
		},
	}

	makeEdge := func(t *testing.T, target *url.URL, upPipe *pipeListener, logs *logLines, tc emptyCase) (*Edge, func(*Edge) PassCounts, string) {
		t.Helper()
		tr := NewTransport(upPipe.dial)
		t.Cleanup(tr.CloseIdleConnections)
		e, err := New(Config{
			Token:     token,
			Upstream:  target,
			Boots:     &boots{},
			Transport: tr,
			Logf:      logs.logf,
		})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		if tc.path == authorizePath {
			e.passes.match = func(r *http.Request) bool { return r.URL.Path == authorizePath }
			e.passes.slow = -1
			return e, (*Edge).PassCounts, slowPrefix
		}
		e.settlePasses.slow = -1
		return e, (*Edge).SettlePassCounts, settleSlowPrefix
	}

	rawRequest := func(tc emptyCase) string {
		req := tc.method + " " + tc.path + " HTTP/1.1\r\n" +
			"Host: edge.internal\r\n" +
			TokenHeader + ": " + token + "\r\n"
		if tc.method == http.MethodPost {
			req += "Content-Length: 2\r\n\r\n{}"
		} else {
			req += "\r\n"
		}
		return req
	}

	for i, tc := range cases {
		basePort := 10620 + i*10
		t.Run(tc.name+"/raw_bytes_match_main", func(t *testing.T) {
			runCapture := func(t *testing.T, port int, timed bool) []byte {
				t.Helper()
				var captured []byte
				bubble.Test(t, func(t *testing.T) {
					upstream, upPipe := newPipeServer(port, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						_, _ = io.Copy(io.Discard, r.Body)
						tc.respond(w)
					}))
					t.Cleanup(upstream.Close)
					target, err := url.Parse(upstream.URL)
					if err != nil {
						t.Fatal(err)
					}

					var handler http.Handler
					var e *Edge
					var countsFn func(*Edge) PassCounts
					if timed {
						logs := &logLines{}
						e, countsFn, _ = makeEdge(t, target, upPipe, logs, tc)
						handler = e
					} else {
						mainTr := &http.Transport{
							DialContext:        upPipe.dial,
							DisableCompression: true,
						}
						t.Cleanup(mainTr.CloseIdleConnections)
						proxy := newMainProxy(target, mainTr)
						handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							proxy.ServeHTTP(w, r.WithContext(withCaller(r)))
						})
					}

					var wireConn atomic.Pointer[captureWriteConn]
					srv, edgePipe := newPipeServer(port+1, false, func(ln net.Listener) net.Listener {
						return &wrapConnListener{Listener: ln, wrap: func(c net.Conn) net.Conn {
							cw := &captureWriteConn{Conn: c}
							wireConn.Store(cw)
							return cw
						}}
					}, handler)

					rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
					if err != nil {
						t.Fatal(err)
					}
					if _, err := io.WriteString(rawConn, rawRequest(tc)); err != nil {
						t.Fatal(err)
					}
					br := bufio.NewReader(rawConn)
					resp, err := http.ReadResponse(br, &http.Request{Method: tc.method})
					if err != nil {
						t.Fatalf("read response: %v", err)
					}
					body, err := io.ReadAll(resp.Body)
					_ = resp.Body.Close()
					if err != nil {
						t.Fatalf("read body: %v", err)
					}
					if resp.StatusCode != tc.wantStatus || len(body) != 0 {
						t.Fatalf("response = status=%d body=%q, want status=%d empty body", resp.StatusCode, body, tc.wantStatus)
					}
					_ = rawConn.Close()
					srv.Close()
					synctest.Wait()

					if timed {
						e.FlushPasses()
						c := countsFn(e)
						if c.Passes != 1 || c.Aborted != 0 || c.Status[strconv.Itoa(tc.wantStatus)] != 1 {
							t.Fatalf("timed counts = %+v, want passes=1 aborted=0 status=%d", c, tc.wantStatus)
						}
					}
					cw := wireConn.Load()
					if cw == nil {
						t.Fatal("wire connection was not captured")
					}
					captured = cw.written()
				})
				return captured
			}

			wantRaw := runCapture(t, basePort, false)
			gotRaw := runCapture(t, basePort+2, true)
			if len(wantRaw) == 0 {
				t.Fatal("main proxy wrote no bytes")
			}
			if !bytes.Equal(gotRaw, wantRaw) {
				t.Fatalf("raw wire bytes differ from main:\n got: %q\nwant: %q", gotRaw, wantRaw)
			}
		})

		// The headers of an answer with no body are written either by the
		// proxy's own immediate flush, inside the pass, or by Go's server after
		// the handler returns, whichever goroutine comes first, as on main. A
		// failed write of them never counts the pass cut: the caller is gone.
		t.Run(tc.name+"/failed_header_write_is_never_cut", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upstream, upPipe := newPipeServer(basePort+6, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					tc.respond(w)
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}

				logs := &logLines{}
				e, countsFn, prefix := makeEdge(t, target, upPipe, logs, tc)
				handlerDone := make(chan struct{})
				var doneOnce sync.Once
				srv, edgePipe := newPipeServer(basePort+7, false, func(ln net.Listener) net.Listener {
					return &wrapConnListener{Listener: ln, wrap: func(c net.Conn) net.Conn {
						return &errWriteConn{Conn: c, err: errors.New("broken pipe")}
					}}
				}, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					defer doneOnce.Do(func() { close(handlerDone) })
					e.ServeHTTP(w, r)
				}))
				t.Cleanup(srv.Close)

				rawConn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				defer rawConn.Close()
				if _, err := io.WriteString(rawConn, rawRequest(tc)); err != nil {
					t.Fatal(err)
				}
				<-handlerDone
				_ = rawConn.Close()
				synctest.Wait()
				e.FlushPasses()

				c := countsFn(e)
				wantStatus := strconv.Itoa(tc.wantStatus)
				if c.Passes != 1 || c.Aborted > 1 || c.Cut != 0 || c.Status[wantStatus] != 1 {
					t.Fatalf("counts = %+v, want passes=1 cut=0 status[%s]=1", c, wantStatus)
				}
				slowLines := logs.with(prefix)
				if len(slowLines) != 1 {
					t.Fatalf("slow lines = %v, want 1", slowLines)
				}
				f := fields(t, slowLines[0])
				if f["status"] != wantStatus || f["aborted"] != strconv.FormatBool(c.Aborted == 1) || f["cut"] != "false" {
					t.Fatalf("slow line = %v, want status=%s aborted as counted (%d) cut=false", f, wantStatus, c.Aborted)
				}
			})
		})
	}
}

type closeWriteHeldFinalConn struct {
	heldFinalWriteConn
}

func (c *closeWriteHeldFinalConn) CloseWrite() error { return nil }

func TestUpgradeHalfCloseMatchesMain(t *testing.T) {
	upgradeHandler := func(upErr chan<- error) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !strings.EqualFold(r.Header.Get("Upgrade"), "echo") {
				upErr <- fmt.Errorf("unexpected upgrade header %q", r.Header.Get("Upgrade"))
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			_, _ = io.ReadAll(r.Body)
			conn, brw, err := http.NewResponseController(w).Hijack()
			if err != nil {
				upErr <- err
				return
			}
			defer conn.Close()
			if err := conn.SetDeadline(time.Now().Add(30 * time.Second)); err != nil {
				upErr <- err
				return
			}
			if _, err := brw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: echo\r\n\r\n"); err != nil {
				upErr <- err
				return
			}
			if err := brw.Flush(); err != nil {
				upErr <- err
				return
			}
			// Wait for the caller's half-close (EOF) before sending the reply,
			// so dropping CloseWrite loses the reply.
			cmd, err := io.ReadAll(brw)
			if err != nil {
				upErr <- err
				return
			}
			if _, err := io.WriteString(conn, "reply:"+string(cmd)); err != nil {
				upErr <- err
				return
			}
			upErr <- nil
		})
	}

	for _, timed := range []bool{false, true} {
		t.Run(fmt.Sprintf("tcp_101_half_close_reads_upstream_reply_timed_%t", timed), func(t *testing.T) {
			upErr := make(chan error, 1)
			upSrv := httptest.NewServer(upgradeHandler(upErr))
			t.Cleanup(upSrv.Close)

			target, err := url.Parse(upSrv.URL)
			if err != nil {
				t.Fatal(err)
			}
			tr := NewTransport(nil)
			t.Cleanup(tr.CloseIdleConnections)
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      func(string, ...any) {},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			served := make(chan struct{}, 1)
			edgeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				e.ServeHTTP(w, r)
				served <- struct{}{}
			}))
			t.Cleanup(edgeSrv.Close)

			conn, err := net.Dial("tcp", edgeSrv.Listener.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			tcpConn, ok := conn.(*net.TCPConn)
			if !ok {
				t.Fatalf("dialed conn = %T, want *net.TCPConn", conn)
			}
			if err := tcpConn.SetDeadline(time.Now().Add(30 * time.Second)); err != nil {
				t.Fatal(err)
			}

			req := "GET /internal/gateway/upgrade HTTP/1.1\r\n" +
				"Host: edge.internal\r\n" +
				"Connection: Upgrade\r\n" +
				"Upgrade: echo\r\n\r\n"
			if timed {
				req = settleUpgrade
			}
			if _, err := io.WriteString(tcpConn, req); err != nil {
				t.Fatal(err)
			}
			br := bufio.NewReader(tcpConn)
			resp, err := http.ReadResponse(br, nil)
			if err != nil {
				t.Fatalf("read 101 response: %v", err)
			}
			if resp.StatusCode != http.StatusSwitchingProtocols {
				t.Fatalf("status = %d, want 101", resp.StatusCode)
			}
			if _, err := io.WriteString(tcpConn, "hello-tcp\n"); err != nil {
				t.Fatalf("write command: %v", err)
			}
			if err := tcpConn.CloseWrite(); err != nil {
				t.Fatalf("CloseWrite: %v", err)
			}
			reply, err := io.ReadAll(br)
			if err != nil {
				t.Fatalf("read reply after half-close: %v", err)
			}
			if string(reply) != "reply:hello-tcp\n" {
				t.Fatalf("reply = %q, want %q", reply, "reply:hello-tcp\n")
			}
			if err := <-upErr; err != nil {
				t.Fatalf("upstream error: %v", err)
			}
			select {
			case <-served:
			case <-time.After(30 * time.Second):
				t.Fatal("the edge's handler did not return")
			}
			e.FlushPasses()
			if c := e.SettlePassCounts(); timed && (c.Passes != 1 || c.Status["101"] != 1 || c.Aborted != 0 || c.Cut != 0) {
				t.Fatalf("counts = %+v, want one 101 pass neither aborted nor cut", c)
			} else if !timed && c.Passes != 0 {
				t.Fatalf("counts = %+v, want no settle pass", c)
			}
		})
	}

	for _, timed := range []bool{false, true} {
		t.Run(fmt.Sprintf("tls_101_half_close_reads_upstream_reply_timed_%t", timed), func(t *testing.T) {
			upErr := make(chan error, 1)
			upSrv := httptest.NewTLSServer(upgradeHandler(upErr))
			t.Cleanup(upSrv.Close)

			target, err := url.Parse(upSrv.URL)
			if err != nil {
				t.Fatal(err)
			}
			tr := NewTransport(nil)
			tr.TLSClientConfig = upSrv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
			t.Cleanup(tr.CloseIdleConnections)
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      func(string, ...any) {},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)

			served := make(chan struct{}, 1)
			edgeSrv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				e.ServeHTTP(w, r)
				served <- struct{}{}
			}))
			t.Cleanup(edgeSrv.Close)

			clientTLS := edgeSrv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
			tlsConn, err := tls.Dial("tcp", edgeSrv.Listener.Addr().String(), clientTLS)
			if err != nil {
				t.Fatal(err)
			}
			defer tlsConn.Close()
			if err := tlsConn.SetDeadline(time.Now().Add(30 * time.Second)); err != nil {
				t.Fatal(err)
			}

			req := "GET /internal/gateway/upgrade HTTP/1.1\r\n" +
				"Host: edge.internal\r\n" +
				"Connection: Upgrade\r\n" +
				"Upgrade: echo\r\n\r\n"
			if timed {
				req = settleUpgrade
			}
			if _, err := io.WriteString(tlsConn, req); err != nil {
				t.Fatal(err)
			}
			br := bufio.NewReader(tlsConn)
			resp, err := http.ReadResponse(br, nil)
			if err != nil {
				t.Fatalf("read 101 response over TLS: %v", err)
			}
			if resp.StatusCode != http.StatusSwitchingProtocols {
				t.Fatalf("status = %d, want 101", resp.StatusCode)
			}
			if _, err := io.WriteString(tlsConn, "hello-tls\n"); err != nil {
				t.Fatalf("write command over TLS: %v", err)
			}
			if err := tlsConn.CloseWrite(); err != nil {
				t.Fatalf("TLS CloseWrite: %v", err)
			}
			reply, err := io.ReadAll(br)
			if err != nil {
				t.Fatalf("read reply after TLS half-close: %v", err)
			}
			if string(reply) != "reply:hello-tls\n" {
				t.Fatalf("reply = %q, want %q", reply, "reply:hello-tls\n")
			}
			if err := <-upErr; err != nil {
				t.Fatalf("upstream error: %v", err)
			}
			select {
			case <-served:
			case <-time.After(30 * time.Second):
				t.Fatal("the edge's handler did not return")
			}
			e.FlushPasses()
			if c := e.SettlePassCounts(); timed && (c.Passes != 1 || c.Status["101"] != 1 || c.Aborted != 0 || c.Cut != 0) {
				t.Fatalf("counts = %+v, want one 101 pass neither aborted nor cut", c)
			} else if !timed && c.Passes != 0 {
				t.Fatalf("counts = %+v, want no settle pass", c)
			}
		})
	}

	t.Run("wrapper_exposes_close_write_only_when_wrapped_conn_has_it", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			plainPipe := newPipeListener(10680)
			t.Cleanup(func() { _ = plainPipe.Close() })
			go func() {
				if c, err := plainPipe.Accept(); err == nil {
					_ = c.Close()
				}
			}()
			plainTr := NewTransport(plainPipe.dial)
			plainConn, err := plainTr.DialContext(context.Background(), "tcp", plainPipe.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			_ = plainConn.Close()
			if _, ok := plainConn.(interface{ CloseWrite() error }); ok {
				t.Fatalf("wrapped non-CloseWrite conn %T unexpectedly implements CloseWrite", plainConn)
			}

			tlsSrv, tlsPipe := newPipeServer(10681, true, nil, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusNoContent)
			}))
			t.Cleanup(tlsSrv.Close)
			tlsTr := NewTransport(tlsPipe.dial)
			tlsTr.TLSClientConfig = tlsSrv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
			tlsConn, err := tlsTr.DialTLSContext(context.Background(), "tcp", tlsPipe.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			_ = tlsConn.Close()
			if _, ok := tlsConn.(interface{ CloseWrite() error }); !ok {
				t.Fatalf("wrapped TLS conn %T does not implement CloseWrite", tlsConn)
			}
		})

		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = ln.Close() })
		accepted := make(chan struct{})
		go func() {
			defer close(accepted)
			if c, err := ln.Accept(); err == nil {
				_ = c.Close()
			}
		}()
		tcpTr := NewTransport(nil)
		tcpConn, err := tcpTr.DialContext(context.Background(), "tcp", ln.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		_ = tcpConn.Close()
		<-accepted
		if _, ok := tcpConn.(interface{ CloseWrite() error }); !ok {
			t.Fatalf("wrapped TCP conn %T does not implement CloseWrite", tcpConn)
		}
	})

	t.Run("close_write_wrapper_still_times_held_final_flush", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			upstream, upPipe := newPipeServer(10682, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.ReadAll(r.Body)
				time.Sleep(20 * time.Millisecond)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}

			var holdFinal atomic.Bool
			var preFinalWrites, heldCount atomic.Int32
			tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				return &closeWriteHeldFinalConn{
					heldFinalWriteConn: heldFinalWriteConn{
						Conn:           c,
						holdAfter:      &holdFinal,
						delay:          80 * time.Millisecond,
						preWroteWrites: &preFinalWrites,
						heldWrites:     &heldCount,
					},
				}, nil
			})
			t.Cleanup(tr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1
			e.proxy.Transport = afterTheEdge{RoundTripper: e.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) { holdFinal.Store(true) }}
			}}

			srv, edgePipe := newPipeServer(10683, false, nil, e)
			t.Cleanup(srv.Close)
			clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			largeBody := `{"pad":"` + strings.Repeat("a", 5000) + `"}`
			req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, io.NopCloser(strings.NewReader(largeBody)))
			if err != nil {
				t.Fatal(err)
			}
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)
			resp, err := client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			body, err := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err != nil || resp.StatusCode != http.StatusOK || string(body) != `{"ok":true}` {
				t.Fatalf("response = status=%d body=%q err=%v", resp.StatusCode, body, err)
			}
			synctest.Wait()
			e.FlushPasses()

			if heldCount.Load() != 1 {
				t.Fatalf("held final writes = %d, want 1", heldCount.Load())
			}
			c := e.SettlePassCounts()
			if c.Passes != 1 || c.Added["le_100ms"] != 1 || c.Added["le_5ms"] != 0 {
				t.Fatalf("counts = %+v, want added[le_100ms]=1", c)
			}
			f := fields(t, logs.with(settleSlowPrefix)[0])
			if ms(t, f, "write_ms") != 80 || ms(t, f, "python_ms") != 20 || ms(t, f, "total_ms") != 100 {
				t.Fatalf("slow line = %v, want write_ms=80 python_ms=20 total_ms=100", f)
			}
		})
	})
}

type stagedEarlyAnswerBody struct {
	parts          [][]byte
	partIndex      int
	waitBeforeLast <-chan struct{}
	onLastByte     func()
}

func (b *stagedEarlyAnswerBody) Read(p []byte) (int, error) {
	if b.partIndex >= len(b.parts) {
		return 0, io.EOF
	}
	if b.partIndex == len(b.parts)-1 && b.waitBeforeLast != nil {
		<-b.waitBeforeLast
		b.waitBeforeLast = nil
		if b.onLastByte != nil {
			b.onLastByte()
		}
	}
	part := b.parts[b.partIndex]
	n := copy(p, part)
	b.parts[b.partIndex] = part[n:]
	if len(b.parts[b.partIndex]) == 0 {
		b.partIndex++
		if b.partIndex == len(b.parts) {
			return n, io.EOF
		}
	}
	return n, nil
}

func (b *stagedEarlyAnswerBody) Close() error { return nil }

func TestEarly413WhileUpstreamWriteBlockedMatchesMainAndCountsAdded(t *testing.T) {
	const want413Body = `{"error":"too large"}`
	const want200Body = `{"ok":true}`

	type outcome struct {
		status1       int
		body1         string
		resp1Close    bool
		status2       int
		body2         string
		reused        bool
		answeredAt    time.Duration
		writeFailedAt time.Duration
		lastByteAt    time.Duration
		counts        PassCounts
		slowLines     []string
	}

	runMode := func(t *testing.T, portBase int, path string, chunked bool) outcome {
		t.Helper()
		// In a bubble, so the caller's and the edge's transports wait on the
		// bubble's clock (the caller's reuse waits up to 50 ms for its write to
		// report done) and the staged times are the clock argument's alone.
		var out outcome
		bubble.Test(t, func(t *testing.T) {
			baseTime := time.Date(2026, 11, 4, 16, 0, 0, 0, time.UTC)
			var nowNS atomic.Int64
			nowNS.Store(baseTime.UnixNano())
			clock := func() time.Time { return time.Unix(0, nowNS.Load()).UTC() }
			setAt := func(d time.Duration) { nowNS.Store(baseTime.Add(d).UnixNano()) }
			sinceStart := func() time.Duration { return time.Duration(nowNS.Load() - baseTime.UnixNano()) }

			var reqNum atomic.Int32
			writeHeld := make(chan struct{})
			markWriteHeld := sync.OnceFunc(func() { close(writeHeld) })
			upstreamAnswered := make(chan struct{})
			markUpstreamAnswered := sync.OnceFunc(func() { close(upstreamAnswered) })
			body413Read := make(chan struct{})
			markBody413Read := sync.OnceFunc(func() { close(body413Read) })
			releaseWrite := make(chan struct{})
			unblockWrite := sync.OnceFunc(func() { close(releaseWrite) })
			t.Cleanup(unblockWrite)
			wroteReqErr := make(chan struct{})
			markWroteReqErr := sync.OnceFunc(func() { close(wroteReqErr) })
			releaseLastByte := make(chan struct{})
			unblockLastByte := sync.OnceFunc(func() { close(releaseLastByte) })
			t.Cleanup(unblockLastByte)

			var answeredAt, writeFailedAt, lastByteAt atomic.Int64

			upstream, upPipe := newPipeServer(portBase, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if reqNum.Load() == 1 {
					// Read one body byte so upstream's bufio.Reader drains the
					// first 512 bytes from upPipe and the next bytes hit
					// holdWriteConn's limit.
					if _, err := io.ReadFull(r.Body, make([]byte, 1)); err != nil {
						return
					}
					<-writeHeld
					setAt(10 * time.Millisecond)
					// Connection: close lets the upstream test server send 413
					// without draining; ReverseProxy strips hop-by-hop headers.
					w.Header().Set("Connection", "close")
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("Content-Length", strconv.Itoa(len(want413Body)))
					w.WriteHeader(http.StatusRequestEntityTooLarge)
					_, _ = io.WriteString(w, want413Body)
					w.(http.Flusher).Flush()
					answeredAt.Store(int64(sinceStart()))
					markUpstreamAnswered()
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = io.WriteString(w, want200Body)
			}))
			t.Cleanup(upstream.Close)
			target, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}

			// Drive the exact causal sequence with no real-time sleeps:
			// 10 ms: 413 headers and body arrive while upstream write is held;
			// 100 ms: upstream write fails and WroteRequest reports the error;
			// 1.5 s: caller sends its last byte.
			coordDone := make(chan struct{})
			stopCoord := make(chan struct{})
			go func() {
				defer close(coordDone)
				select {
				case <-body413Read:
				case <-stopCoord:
					return
				}
				select {
				case <-upstreamAnswered:
				case <-stopCoord:
					return
				}
				setAt(100 * time.Millisecond)
				unblockWrite()
				select {
				case <-wroteReqErr:
				case <-stopCoord:
					return
				}
				setAt(1500 * time.Millisecond)
				unblockLastByte()
			}()
			t.Cleanup(func() {
				close(stopCoord)
				unblockWrite()
				unblockLastByte()
				<-coordDone
			})

			tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
				c, err := upPipe.dial(ctx, network, addr)
				if err != nil {
					return nil, err
				}
				if reqNum.Load() == 1 {
					return &holdWriteConn{
						Conn:    c,
						limit:   512,
						release: releaseWrite,
						entered: markWriteHeld,
						onDone:  func() { writeFailedAt.Store(int64(sinceStart())) },
						err:     errors.New("upstream write failed"),
					}, nil
				}
				return c, nil
			})
			t.Cleanup(tr.CloseIdleConnections)

			logs := &logLines{}
			e, err := New(Config{
				Token:     token,
				Upstream:  target,
				Boots:     &boots{},
				Clock:     clock,
				Transport: tr,
				Logf:      logs.logf,
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(e.FlushPasses)
			e.settlePasses.slow = -1

			// Observe when the 413 body has been read to EOF and when
			// WroteRequest has reported the failed upstream write.
			origModify := e.proxy.ModifyResponse
			e.proxy.ModifyResponse = func(resp *http.Response) error {
				if err := origModify(resp); err != nil {
					return err
				}
				if resp.StatusCode == http.StatusRequestEntityTooLarge {
					resp.Body = &hookBody{
						ReadCloser: resp.Body,
						onAfterRead: func(_ int, err error) {
							if err == io.EOF {
								markBody413Read()
							}
						},
					}
				}
				return nil
			}
			e.proxy.Transport = afterTheEdge{RoundTripper: e.proxy.Transport, trace: func() *httptrace.ClientTrace {
				return &httptrace.ClientTrace{
					WroteRequest: func(info httptrace.WroteRequestInfo) {
						if info.Err != nil {
							markWroteReqErr()
						}
					},
				}
			}}

			handlerDone := make(chan struct{}, 2)
			srv, edgePipe := newPipeServer(portBase+1, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer func() { handlerDone <- struct{}{} }()
				e.ServeHTTP(w, r)
			}))
			t.Cleanup(srv.Close)

			clientTr := &http.Transport{
				DisableCompression: true,
				DialContext:        edgePipe.dial,
			}
			t.Cleanup(clientTr.CloseIdleConnections)
			client := &http.Client{Transport: clientTr}

			part1 := bytes.Repeat([]byte("a"), 8192)
			part2 := []byte("z")
			reqBody := &stagedEarlyAnswerBody{
				parts:          [][]byte{part1, part2},
				waitBeforeLast: releaseLastByte,
				onLastByte:     func() { lastByteAt.Store(int64(sinceStart())) },
			}
			req1, err := http.NewRequest(http.MethodPost, srv.URL+path, reqBody)
			if err != nil {
				t.Fatal(err)
			}
			if chunked {
				req1.ContentLength = -1
			} else {
				req1.ContentLength = int64(len(part1) + len(part2))
			}
			req1.Header.Set(TokenHeader, token)

			reqNum.Store(1)
			resp1, err := client.Do(req1)
			if err != nil {
				t.Fatalf("request 1 failed: %v", err)
			}
			body1, err := io.ReadAll(resp1.Body)
			closeErr1 := resp1.Body.Close()
			if err != nil {
				t.Fatalf("read request 1 body: %v", err)
			}
			if closeErr1 != nil {
				t.Fatalf("close request 1 body: %v", closeErr1)
			}
			<-handlerDone

			var reused, sawConn atomic.Bool
			req2, err := http.NewRequest(http.MethodPost, srv.URL+path, strings.NewReader(`{"ok":2}`))
			if err != nil {
				t.Fatal(err)
			}
			req2.Header.Set(TokenHeader, token)
			req2 = req2.WithContext(httptrace.WithClientTrace(req2.Context(), &httptrace.ClientTrace{
				GotConn: func(info httptrace.GotConnInfo) {
					sawConn.Store(true)
					reused.Store(info.Reused)
				},
			}))
			reqNum.Store(2)
			resp2, err := client.Do(req2)
			if err != nil {
				t.Fatalf("request 2 failed: %v", err)
			}
			body2, err := io.ReadAll(resp2.Body)
			closeErr2 := resp2.Body.Close()
			if err != nil {
				t.Fatalf("read request 2 body: %v", err)
			}
			if closeErr2 != nil {
				t.Fatalf("close request 2 body: %v", closeErr2)
			}
			if !sawConn.Load() {
				t.Fatal("request 2 did not report GotConn")
			}
			<-handlerDone

			e.FlushPasses()
			out = outcome{
				status1:       resp1.StatusCode,
				body1:         string(body1),
				resp1Close:    resp1.Close,
				status2:       resp2.StatusCode,
				body2:         string(body2),
				reused:        reused.Load(),
				answeredAt:    time.Duration(answeredAt.Load()),
				writeFailedAt: time.Duration(writeFailedAt.Load()),
				lastByteAt:    time.Duration(lastByteAt.Load()),
				counts:        e.SettlePassCounts(),
				slowLines:     logs.with(settleSlowPrefix),
			}
		})
		return out
	}

	for i, tc := range []struct {
		name    string
		chunked bool
	}{
		{"declared_content_length", false},
		{"chunked", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			untimed := runMode(t, 10690+i*4, "/internal/gateway/other", tc.chunked)
			timed := runMode(t, 10690+i*4+2, settlePath, tc.chunked)

			for label, got := range map[string]outcome{"untimed": untimed, "timed": timed} {
				if got.status1 != http.StatusRequestEntityTooLarge || got.body1 != want413Body {
					t.Fatalf("%s request 1 = status=%d body=%q, want 413 %q", label, got.status1, got.body1, want413Body)
				}
				if got.status2 != http.StatusOK || got.body2 != want200Body {
					t.Fatalf("%s request 2 = status=%d body=%q, want 200 %q", label, got.status2, got.body2, want200Body)
				}
				if got.answeredAt != 10*time.Millisecond || got.writeFailedAt != 100*time.Millisecond ||
					got.lastByteAt != 1500*time.Millisecond {
					t.Fatalf("%s timings: answered=%v writeFailed=%v lastByte=%v, want 10ms/100ms/1.5s",
						label, got.answeredAt, got.writeFailedAt, got.lastByteAt)
				}
			}
			if !untimed.reused {
				t.Fatalf("main oracle did not reuse connection: resp1Close=%v reused=%v", untimed.resp1Close, untimed.reused)
			}
			if timed.resp1Close != untimed.resp1Close || timed.reused != untimed.reused {
				t.Fatalf("timed connection reuse diverged from main: timed(close=%v reused=%v) untimed(close=%v reused=%v)",
					timed.resp1Close, timed.reused, untimed.resp1Close, untimed.reused)
			}

			c := timed.counts
			if c.Passes != 2 || c.Aborted != 0 || c.Cut != 0 ||
				c.Added["gt_1s"] != 1 || c.Added["le_5ms"] != 1 ||
				c.Status["413"] != 1 || c.Status["200"] != 1 {
				t.Fatalf("timed counts = %+v, want passes=2 aborted=0 cut=0 added[gt_1s]=1 le_5ms=1 status 413=1 200=1", c)
			}
			if len(timed.slowLines) != 2 {
				t.Fatalf("slow lines = %v, want 2", timed.slowLines)
			}
			f := fields(t, timed.slowLines[0])
			if f["status"] != "413" || f["aborted"] != "false" || f["cut"] != "false" ||
				f["phase"] != PassPhaseWrite ||
				ms(t, f, "total_ms") != 1500 || ms(t, f, "edge_ms") != 0 || ms(t, f, "conn_ms") != 0 ||
				ms(t, f, "write_ms") != 1500 || ms(t, f, "python_ms") != 0 || ms(t, f, "response_ms") != 0 ||
				ms(t, f, "body_ms") != 0 || ms(t, f, "write_errors") != 1 {
				t.Fatalf("first pass slow line = %v, want status=413 phase=write total_ms=1500 write_ms=1500 python_ms=0 response_ms=0 body_ms=0 write_errors=1", f)
			}
		})
	}
}

// TestUnwritableUpstreamStatusCountsNone checks that a status Go's server
// cannot write (here 099, which Go's client parses as 99) is counted as none
// and as cut, not as a status key a reader of the totals cannot read: the
// proxy's forward panics and the caller gets no answer.
func TestUnwritableUpstreamStatusCountsNone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		upPipe := newPipeListener(10971)
		t.Cleanup(func() { _ = upPipe.Close() })
		go func() {
			conn, err := upPipe.Accept()
			if err != nil {
				return
			}
			defer conn.Close()
			req, err := http.ReadRequest(bufio.NewReader(conn))
			if err != nil {
				return
			}
			_, _ = io.Copy(io.Discard, req.Body)
			_, _ = io.WriteString(conn, "HTTP/1.1 099 Invalid\r\nContent-Length: 0\r\n\r\n")
		}()
		target, err := url.Parse("http://" + upPipe.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		tr := NewTransport(upPipe.dial)
		t.Cleanup(tr.CloseIdleConnections)
		e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Transport: tr, Logf: (&logLines{}).logf})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		srv, edgePipe := newPipeServer(10972, false, nil, e)
		srv.Config.ErrorLog = log.New(io.Discard, "", 0)
		t.Cleanup(srv.Close)
		clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
		t.Cleanup(clientTr.CloseIdleConnections)

		req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath, strings.NewReader(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(TokenHeader, token)
		if resp, err := (&http.Client{Transport: clientTr}).Do(req); err == nil {
			_ = resp.Body.Close()
			t.Fatalf("caller got status %d, want no answer", resp.StatusCode)
		}
		synctest.Wait()
		e.FlushPasses()
		c := e.SettlePassCounts()
		if c.Passes != 1 || c.Status["none"] != 1 || len(c.Status) != 1 || c.Cut != 1 || c.Aborted != 0 {
			t.Fatalf("counts = %+v, want one pass with status none, cut and not aborted", c)
		}
	})
}

// settleUpgrade is a timed settle that asks to switch to the tests' echo
// protocol.
const settleUpgrade = "POST " + settlePath + " HTTP/1.1\r\nHost: edge.internal\r\n" + TokenHeader + ": " + token +
	"\r\nContent-Length: 2\r\nConnection: Upgrade\r\nUpgrade: echo\r\n\r\n{}"

// resetAtEOFConn turns a read's io.EOF into a connection reset once reset is
// set, as a peer that resets the connection does.
type resetAtEOFConn struct {
	net.Conn
	reset *atomic.Bool
}

func (c resetAtEOFConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if err == io.EOF && c.reset.Load() {
		err = syscall.ECONNRESET
	}
	return n, err
}

type resetAtEOFListener struct {
	net.Listener
	reset *atomic.Bool
}

func (l resetAtEOFListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return resetAtEOFConn{Conn: c, reset: l.reset}, nil
}

// failHalfCloseConn can half-close, and its half-close fails, as a TLS
// close_notify that cannot be sent does.
type failHalfCloseConn struct{ net.Conn }

func (failHalfCloseConn) CloseWrite() error { return errors.New("half-close failed") }

// goneCallerConn's writes fail, as a caller's connection that has gone does.
type goneCallerConn struct{ net.Conn }

func (goneCallerConn) Write([]byte) (int, error) { return 0, syscall.EPIPE }

type goneCallerListener struct{ net.Listener }

func (l goneCallerListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return goneCallerConn{c}, nil
}

type failHalfCloseListener struct{ net.Listener }

func (l failHalfCloseListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return failHalfCloseConn{c}, nil
}

// TestTimedSettleTunnelThatBreaksIsAborted checks that a timed settle's 101
// tunnel that breaks on either side, or a 101 the proxy drops for an answer
// of its own, is counted aborted, and cut unless the caller broke it, as a
// broken copy of any other answer is, and that a tunnel Python ends is
// neither.
func TestTimedSettleTunnelThatBreaksIsAborted(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		port                     int
		upgradeTo                string
		pythonCloses             bool
		resetPython, resetCaller bool
		failPythonHalfClose      bool
		failCallerHalfClose      bool
		failCallerWrites         bool
		callerEnds               bool
		wantAborted, wantCut     int64
	}{
		{name: "python ends it", port: 10975, pythonCloses: true},
		{name: "python resets it", port: 10977, pythonCloses: true, resetPython: true, wantAborted: 1, wantCut: 1},
		{name: "caller resets it", port: 10979, resetCaller: true, callerEnds: true, wantAborted: 1},
		{name: "python's half-close fails", port: 10981, failPythonHalfClose: true, callerEnds: true,
			wantAborted: 1, wantCut: 1},
		{name: "the caller's half-close fails", port: 10983, pythonCloses: true, failCallerHalfClose: true,
			wantAborted: 1},
		{name: "python switches to another protocol", port: 10985, upgradeTo: "other", pythonCloses: true,
			wantAborted: 1, wantCut: 1},
		{name: "the 101 cannot reach the caller", port: 10987, pythonCloses: true, failCallerWrites: true,
			wantAborted: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				upgradeTo := cmp.Or(tc.upgradeTo, "echo")
				upstream, upPipe := newPipeServer(tc.port, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.ReadAll(r.Body)
					conn, brw, err := http.NewResponseController(w).Hijack()
					if err != nil {
						return
					}
					defer conn.Close()
					_, _ = brw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: " + upgradeTo + "\r\n\r\nbye")
					_ = brw.Flush()
					if !tc.pythonCloses {
						_, _ = io.ReadAll(brw)
					}
				}))
				t.Cleanup(upstream.Close)
				target, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				var resetPython, resetCaller atomic.Bool
				resetPython.Store(tc.resetPython)
				resetCaller.Store(tc.resetCaller)
				tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
					c, err := upPipe.dial(ctx, network, addr)
					if err != nil {
						return nil, err
					}
					if tc.failPythonHalfClose {
						return failHalfCloseConn{c}, nil
					}
					return resetAtEOFConn{Conn: c, reset: &resetPython}, nil
				})
				t.Cleanup(tr.CloseIdleConnections)
				e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Transport: tr, Logf: (&logLines{}).logf})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(e.FlushPasses)
				srv, edgePipe := newPipeServer(tc.port+1, false, func(l net.Listener) net.Listener {
					if tc.failCallerHalfClose {
						return failHalfCloseListener{l}
					}
					if tc.failCallerWrites {
						return goneCallerListener{l}
					}
					return resetAtEOFListener{Listener: l, reset: &resetCaller}
				}, e)
				t.Cleanup(srv.Close)

				conn, err := edgePipe.dial(context.Background(), "tcp", edgePipe.Addr().String())
				if err != nil {
					t.Fatal(err)
				}
				defer conn.Close()
				if _, err := io.WriteString(conn, settleUpgrade); err != nil {
					t.Fatal(err)
				}
				br := bufio.NewReader(conn)
				resp, err := http.ReadResponse(br, nil)
				if tc.failCallerWrites {
					if err == nil {
						t.Fatalf("answer = %d, want none", resp.StatusCode)
					}
				} else if err != nil {
					t.Fatal(err)
				} else if tc.upgradeTo != "" {
					// The proxy answers itself, as on main.
					_ = resp.Body.Close()
					if resp.StatusCode != http.StatusBadGateway {
						t.Fatalf("answer = %d, want 502", resp.StatusCode)
					}
					_ = conn.Close()
				} else {
					if resp.StatusCode != http.StatusSwitchingProtocols {
						t.Fatalf("answer = %d, want 101", resp.StatusCode)
					}
					reply := make([]byte, 3)
					if _, err := io.ReadFull(br, reply); err != nil || string(reply) != "bye" {
						t.Fatalf("reply = %q, %v, want bye", reply, err)
					}
					if tc.callerEnds {
						_ = conn.Close()
					} else if rest, err := io.ReadAll(br); err != nil || len(rest) != 0 {
						t.Fatalf("after the reply = %q, %v, want the end", rest, err)
					}
				}
				synctest.Wait()
				e.FlushPasses()
				c := e.SettlePassCounts()
				if c.Passes != 1 || c.Status["101"] != 1 || c.Aborted != tc.wantAborted || c.Cut != tc.wantCut {
					t.Fatalf("counts = %+v, want one 101 pass, aborted %d and cut %d", c, tc.wantAborted, tc.wantCut)
				}
			})
		})
	}
}

// TestTunnelEndCountsOnlyBreaks checks which of a tunnel side's errors count
// as a break: not a read's io.EOF, and nothing after the proxy closed the
// side, whose own close fails the other copy's read or write.
func TestTunnelEndCountsOnlyBreaks(t *testing.T) {
	for _, tc := range []struct {
		name   string
		err    error
		read   bool
		closed bool
		want   bool
	}{
		{"read reset", syscall.ECONNRESET, true, false, true},
		{"write reset", syscall.ECONNRESET, false, false, true},
		{"write after the peer's end", io.EOF, false, false, true},
		{"read end", io.EOF, true, false, false},
		{"read after the proxy's close", net.ErrClosed, true, true, false},
		{"write after the proxy's close", io.ErrClosedPipe, false, true, false},
		{"no error", nil, true, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			broke := false
			end := tunnelEnd{broke: func() { broke = true }}
			end.closed.Store(tc.closed)
			end.saw(tc.err, tc.read)
			if broke != tc.want {
				t.Fatalf("broke = %t, want %t", broke, tc.want)
			}
		})
	}
	t.Run("each side keeps CloseWrite only when what it wraps has it", func(t *testing.T) {
		plain, other := net.Pipe()
		t.Cleanup(func() { _ = plain.Close(); _ = other.Close() })
		withCW := struct {
			net.Conn
			closeWriter
		}{plain, nil}
		for _, tc := range []struct {
			name string
			got  any
			want bool
		}{
			{"caller without", wrapTunnelConn(plain, func() {}), false},
			{"caller with", wrapTunnelConn(withCW, func() {}), true},
			{"python without", wrapTunnelBody(plain, func() {}), false},
			{"python with", wrapTunnelBody(withCW, func() {}), true},
		} {
			if _, ok := tc.got.(closeWriter); ok != tc.want {
				t.Fatalf("%s: %T has CloseWrite %t, want %t", tc.name, tc.got, ok, tc.want)
			}
		}
	})
}

// TestAPassKeepsTheCallerAsItWasWhenItsOutcomeWasKnown checks that a pass
// whose outcome is known before it ends (a broken tunnel, an answer the proxy
// dropped, a status that cannot be written) is cut by the caller's state
// then, not by a later failure or cancellation.
func TestAPassKeepsTheCallerAsItWasWhenItsOutcomeWasKnown(t *testing.T) {
	answer := func(pt *passTimer, status int) *passTrace {
		now := time.Now()
		return &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: status}
	}
	for _, c := range []struct {
		name                 string
		outcome              func(p *passTrace, ctx context.Context, cancel func())
		wantAborted, wantCut int64
	}{
		{"python broke the tunnel, then the caller failed", func(p *passTrace, ctx context.Context, cancel func()) {
			p.markTunnelBroke(ctx)
			p.markCallerWriteFailed()
			cancel()
		}, 1, 1},
		// A failed write to the caller cannot be ordered against a break on
		// Python's side, so the break is the edge's.
		{"the caller's write failed, then python broke the tunnel", func(p *passTrace, ctx context.Context, cancel func()) {
			p.markCallerWriteFailed()
			p.markTunnelBroke(ctx)
		}, 1, 1},
		{"the caller left, then python broke the tunnel", func(p *passTrace, ctx context.Context, cancel func()) {
			cancel()
			p.markTunnelBroke(ctx)
		}, 1, 0},
		{"the proxy dropped the answer, then the caller left", func(p *passTrace, ctx context.Context, cancel func()) {
			p.markAnswerDropped(ctx)
			cancel()
		}, 1, 1},
		{"the caller left, then the proxy dropped the answer", func(p *passTrace, ctx context.Context, cancel func()) {
			cancel()
			p.markAnswerDropped(ctx)
		}, 1, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				p := answer(pt, http.StatusSwitchingProtocols)
				c.outcome(p, ctx, cancel)
				pt.finish(p, ctx, false)
				if got := e.PassCounts(); got.Passes != 1 || got.Aborted != c.wantAborted || got.Cut != c.wantCut {
					t.Fatalf("counts = %+v, want aborted %d and cut %d", got, c.wantAborted, c.wantCut)
				}
			})
		})
	}
	t.Run("a call that failed before Python answered is not dropped again", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
			e := &Edge{passes: pt}
			t.Cleanup(e.FlushPasses)
			p := answer(pt, 0)
			p.markAnswerDropped(context.Background())
			pt.finish(p, context.Background(), false)
			if got := e.PassCounts(); got.Passes != 1 || got.Aborted != 0 || got.Cut != 1 || got.Status["none"] != 1 {
				t.Fatalf("counts = %+v, want one pass with status none, cut and not aborted", got)
			}
		})
	})
	t.Run("a cancellation as the unwritable status is timed does not change it", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var armed atomic.Bool
			// The clock cancels the caller when it is read with armed set:
			// inside RoundTrip, that is when the status's time is taken.
			clock := func() time.Time {
				if armed.Load() {
					cancel()
				}
				return time.Now()
			}
			pt := newPassTimer((&logLines{}).logf, clock, "0123456789abcdef", 0, time.Minute)
			e := &Edge{passes: pt}
			t.Cleanup(e.FlushPasses)
			p := &passTrace{timer: pt, arrived: time.Now(), forwarded: time.Now()}
			req, err := http.NewRequestWithContext(context.WithValue(ctx, passKey{}, p), http.MethodPost,
				"http://python.internal"+settlePath, http.NoBody)
			if err != nil {
				t.Fatal(err)
			}
			tr := tracedTransport{base: roundTripFunc(func(*http.Request) (*http.Response, error) {
				armed.Store(true)
				return &http.Response{StatusCode: 99, Header: http.Header{}, Body: http.NoBody}, nil
			})}
			if _, err := tr.RoundTrip(req); err != nil {
				t.Fatal(err)
			}
			if ctx.Err() == nil {
				t.Fatal("the clock was not read after the status came")
			}
			pt.finish(p, ctx, true)
			if got := e.PassCounts(); got.Passes != 1 || got.Status["none"] != 1 || got.Cut != 1 {
				t.Fatalf("counts = %+v, want one pass with status none and cut", got)
			}
		})
	})
	t.Run("an unwritable status takes the caller as it was then", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
			e := &Edge{passes: pt}
			t.Cleanup(e.FlushPasses)
			p := &passTrace{timer: pt, arrived: time.Now(), forwarded: time.Now()}
			ctx, cancel := context.WithCancel(context.WithValue(context.Background(), passKey{}, p))
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://python.internal"+settlePath, http.NoBody)
			if err != nil {
				t.Fatal(err)
			}
			tr := tracedTransport{base: roundTripFunc(func(*http.Request) (*http.Response, error) {
				return &http.Response{StatusCode: 99, Header: http.Header{}, Body: http.NoBody}, nil
			})}
			if _, err := tr.RoundTrip(req); err != nil {
				t.Fatal(err)
			}
			// The proxy's forward of the status fails after the caller has left.
			cancel()
			pt.finish(p, ctx, true)
			if got := e.PassCounts(); got.Passes != 1 || got.Status["none"] != 1 || got.Cut != 1 {
				t.Fatalf("counts = %+v, want one pass with status none and cut", got)
			}
		})
	})
}

// lockCheckingCtx is a request context that records which locks were held
// when the caller's state was read from it. Read under the pass's lock, a
// cancellation while the reader waited for that lock would change the state;
// read under the caller's lock, a reading that waits on the context (as Go's
// Err does for a cancellation under way) would hold up the other outcomes.
type lockCheckingCtx struct {
	context.Context
	p           *passTrace
	reads       int
	readsLocked int
	readsLoose  int
}

func (c *lockCheckingCtx) Err() error {
	c.reads++
	if c.p.mu.TryLock() {
		c.p.mu.Unlock()
	} else {
		c.readsLocked++
	}
	if c.p.callerMu.TryLock() {
		c.p.callerMu.Unlock()
		c.readsLoose++
	}
	return c.Context.Err()
}

// TestAPassKeepsABoundedNumberOfInterimSpans checks that an answer with
// many interim (1xx) answers keeps only the first maxInterims spans, and
// that forwarding a later one, finished or in progress, counts as Python's:
// never more than the time actually spent forwarding is left out of
// Python's phase.
func TestAPassKeepsABoundedNumberOfInterimSpans(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		p := &passTrace{timer: pt}
		hooks := p.hooks()
		from := time.Now()
		// Each forward takes a different time, so the spans kept tell which.
		var first time.Duration
		// The runbook documents 16 as the limit.
		for i := range 20 {
			if err := hooks.Got1xxResponse(http.StatusEarlyHints, nil); err != nil {
				t.Fatal(err)
			}
			took := time.Duration(10+i) * time.Millisecond
			if i < 16 {
				first += took
			}
			time.Sleep(took)
			p.endInterim()
			time.Sleep(90 * time.Millisecond)
		}
		// One more, still being forwarded.
		if err := hooks.Got1xxResponse(http.StatusEarlyHints, nil); err != nil {
			t.Fatal(err)
		}
		time.Sleep(10 * time.Millisecond)
		to := time.Now()
		p.mu.Lock()
		kept, within := len(p.interims), p.interimWithin(from, to)
		p.mu.Unlock()
		if kept != 16 || within != first {
			t.Fatalf("kept %d spans covering %v, want the first 16 covering %v", kept, within, first)
		}
	})
}

// TestAConnectionWriteDoesNotReadTheRequestUnderTheLocks checks that a write
// on a pass's connection learns whether the request has been cancelled
// without reading its context's Err, which can wait on a cancellation under
// way, while it holds the connection's lock and the pass's; and that a write
// beginning after the cancellation is still not the request's.
func TestAConnectionWriteDoesNotReadTheRequestUnderTheLocks(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		p := &passTrace{timer: pt, arrived: time.Now(), forwarded: time.Now()}
		cancelable, cancel := context.WithCancel(context.Background())
		defer cancel()
		ctx := &lockCheckingCtx{Context: cancelable, p: p}
		local, remote := net.Pipe()
		defer local.Close()
		defer remote.Close()
		go func() { _, _ = io.Copy(io.Discard, remote) }()
		wc := &writeTimedConn{Conn: local}
		req, err := http.NewRequestWithContext(context.WithValue(ctx, passKey{}, p), http.MethodPost,
			"http://python.internal"+settlePath, http.NoBody)
		if err != nil {
			t.Fatal(err)
		}
		var sent time.Time
		tr := tracedTransport{base: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			trace := httptrace.ContextClientTrace(r.Context())
			trace.GetConn("python.internal:80")
			trace.GotConn(httptrace.GotConnInfo{Conn: wc})
			time.Sleep(time.Second)
			if _, err := wc.Write([]byte("POST")); err != nil {
				t.Error(err)
			}
			sent = time.Now()
			cancel()
			time.Sleep(time.Second)
			if _, err := wc.Write([]byte("tail")); err != nil {
				t.Error(err)
			}
			return &http.Response{StatusCode: http.StatusOK, Header: http.Header{}, Body: http.NoBody}, nil
		})}
		if _, err := tr.RoundTrip(req); err != nil {
			t.Fatal(err)
		}
		if ctx.readsLocked != 0 {
			t.Fatalf("the request's context was read %d times with the pass's lock held", ctx.readsLocked)
		}
		p.mu.Lock()
		lastWrite, active := p.lastWrite, p.activeWrites
		p.mu.Unlock()
		if !lastWrite.Equal(sent) || active != 0 {
			t.Fatalf("last write = %v (want %v), active writes = %d: the write after the cancellation was the request's",
				lastWrite, sent, active)
		}
	})
}

// TestTheCallerIsReadWithoutThePassLock checks that each place a pass's
// outcome becomes known reads the caller's state before it takes the pass's
// lock or the caller's.
func TestTheCallerIsReadWithoutThePassLock(t *testing.T) {
	for _, c := range []struct {
		name    string
		outcome func(p *passTrace, ctx context.Context)
	}{
		{"a failed read of Python's answer", func(p *passTrace, ctx context.Context) {
			b := &passResponseBody{ReadCloser: io.NopCloser(iotest.ErrReader(io.ErrUnexpectedEOF)), pass: p, ctx: ctx}
			_, _ = b.Read(make([]byte, 1))
		}},
		{"a tunnel broken on Python's side", func(p *passTrace, ctx context.Context) { p.markTunnelBroke(ctx) }},
		{"an answer the proxy dropped", func(p *passTrace, ctx context.Context) { p.markAnswerDropped(ctx) }},
		{"a failed hijack", func(p *passTrace, ctx context.Context) {
			pw := &passResponseWriter{ResponseWriter: httptest.NewRecorder(), pass: p, ctx: ctx}
			if _, _, err := pw.Hijack(); err == nil {
				t.Fatal("the recorder hijacked")
			}
		}},
		{"an unwritable status", func(p *passTrace, ctx context.Context) {
			req, err := http.NewRequestWithContext(context.WithValue(ctx, passKey{}, p), http.MethodPost,
				"http://python.internal"+settlePath, http.NoBody)
			if err != nil {
				t.Fatal(err)
			}
			tr := tracedTransport{base: roundTripFunc(func(*http.Request) (*http.Response, error) {
				return &http.Response{StatusCode: 99, Header: http.Header{}, Body: http.NoBody}, nil
			})}
			_, _ = tr.RoundTrip(req)
		}},
		{"the pass's end", func(p *passTrace, ctx context.Context) {}},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				now := time.Now()
				p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
					headers: now, status: http.StatusOK}
				ctx := &lockCheckingCtx{Context: context.Background(), p: p}
				c.outcome(p, ctx)
				if early := ctx.reads; c.name != "the pass's end" && early == 0 {
					t.Fatal("the outcome did not read the caller's state")
				}
				pt.finish(p, ctx, false)
				if ctx.reads == 0 || ctx.readsLocked != 0 || ctx.readsLoose != ctx.reads {
					t.Fatalf("caller state read %d times, %d with the pass's lock held, %d without the caller's lock",
						ctx.reads, ctx.readsLocked, ctx.readsLoose)
				}
			})
		})
	}
}

// TestAComparisonsTapOfAnUpgradeTakesTheCaller checks that a 101 that a
// comparison's tap took, which the proxy cannot switch to however the
// protocols match, reads the caller when the tap takes it rather than when
// the proxy later answers for it.
func TestAComparisonsTapOfAnUpgradeTakesTheCaller(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		target, err := url.Parse("http://python.internal")
		if err != nil {
			t.Fatal(err)
		}
		e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Logf: (&logLines{}).logf,
			Transport: roundTripFunc(func(*http.Request) (*http.Response, error) { return nil, io.ErrUnexpectedEOF })})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: e.passes, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		ctx = context.WithValue(context.WithValue(ctx, passKey{}, p), settleJobKey{}, &settleJob{})
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://python.internal"+settlePath, http.NoBody)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Connection", "Upgrade")
		req.Header.Set("Upgrade", "echo")
		a, b := net.Pipe()
		t.Cleanup(func() { _ = a.Close(); _ = b.Close() })
		resp := &http.Response{StatusCode: http.StatusSwitchingProtocols, Request: req, Body: a,
			Header: http.Header{"Connection": {"Upgrade"}, "Upgrade": {"echo"}}}
		if err := e.proxy.ModifyResponse(resp); err != nil {
			t.Fatal(err)
		}
		if _, ok := resp.Body.(io.ReadWriteCloser); ok {
			t.Fatal("the comparison did not tap the answer")
		}
		p.callerMu.Lock()
		known := p.callerDoneKnown
		p.callerMu.Unlock()
		if !known {
			t.Fatal("the caller was not taken when the tap took the answer")
		}
		// The caller leaves before the proxy's ErrorHandler runs.
		cancel()
		p.markAnswerDropped(ctx)
		e.passes.finish(p, ctx, false)
		if got := e.PassCounts(); got.Passes != 1 || got.Aborted != 1 || got.Cut != 1 {
			t.Fatalf("counts = %+v, want one aborted pass, cut", got)
		}
	})
}

// tapOrderCtx records, at each reading of the caller, whether the answer's
// body was already a comparison's tap while the full shadow's tap was not yet
// in.
type tapOrderCtx struct {
	context.Context
	resp                 *http.Response
	job                  *fullJob
	reads, beforeFullTap int
}

func (c *tapOrderCtx) Err() error {
	c.reads++
	if _, writable := c.resp.Body.(io.ReadWriteCloser); !writable && c.job.tap == nil {
		c.beforeFullTap++
	}
	return c.Context.Err()
}

// TestTheFirstTapOfAnUpgradeTakesTheCaller checks that an authorize with
// both comparisons, whose 101 the routing shadow's tap took first, reads the
// caller then, before the full shadow's tap (which waits on its job's lock)
// is put in.
func TestTheFirstTapOfAnUpgradeTakesTheCaller(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		target, err := url.Parse("http://python.internal")
		if err != nil {
			t.Fatal(err)
		}
		e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Logf: (&logLines{}).logf,
			Transport: roundTripFunc(func(*http.Request) (*http.Response, error) { return nil, io.ErrUnexpectedEOF })})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: e.passes, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		job := &fullJob{}
		order := &tapOrderCtx{Context: context.Background(), job: job}
		ctx := context.WithValue(context.WithValue(context.WithValue(order, passKey{}, p), shadowKey{}, &shadowCall{}),
			fullKey{}, job)
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://python.internal"+authorizePath, http.NoBody)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Connection", "Upgrade")
		req.Header.Set("Upgrade", "echo")
		a, b := net.Pipe()
		t.Cleanup(func() { _ = a.Close(); _ = b.Close() })
		resp := &http.Response{StatusCode: http.StatusSwitchingProtocols, Request: req, Body: a,
			Header: http.Header{"Connection": {"Upgrade"}, "Upgrade": {"echo"}}}
		order.resp = resp
		if err := e.proxy.ModifyResponse(resp); err != nil {
			t.Fatal(err)
		}
		if job.tap == nil {
			t.Fatal("the full shadow did not tap the answer")
		}
		if order.reads == 0 || order.beforeFullTap == 0 {
			t.Fatalf("caller read %d times, %d before the full shadow's tap: want the first tap to read it",
				order.reads, order.beforeFullTap)
		}
	})
}

// failFinalFlushConn fails every write once failing is set, as a connection
// that breaks under the flush after WroteRequest does, and then takes
// closeTakes to close. The close's time passes on the pass's clock, as the
// transport holds its connection's lock while closing it.
type failFinalFlushConn struct {
	net.Conn
	failing    *atomic.Bool
	failed     *atomic.Int32
	closeTakes time.Duration
	skew       *atomic.Int64
}

func (c *failFinalFlushConn) Write(p []byte) (int, error) {
	if c.failing.Load() {
		c.failed.Add(1)
		return 0, io.ErrClosedPipe
	}
	return c.Conn.Write(p)
}

func (c *failFinalFlushConn) Close() error {
	if c.failing.Load() {
		c.skew.Add(int64(c.closeTakes))
	}
	return c.Conn.Close()
}

// TestAFailedFinalFlushIsTheWritesTime checks that a request whose last
// flush fails after WroteRequest said it was written, on a connection the
// transport does not retry, counts the failed write and leaves the time Go
// then spends closing the connection in the write, not in Python.
func TestAFailedFinalFlushIsTheWritesTime(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		upstream, upPipe := newPipeServer(11001, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			w.WriteHeader(http.StatusOK)
		}))
		t.Cleanup(upstream.Close)
		target, err := url.Parse(upstream.URL)
		if err != nil {
			t.Fatal(err)
		}
		var failing atomic.Bool
		var failed atomic.Int32
		var skew atomic.Int64
		tr := NewTransport(func(ctx context.Context, network, addr string) (net.Conn, error) {
			c, err := upPipe.dial(ctx, network, addr)
			if err != nil {
				return nil, err
			}
			return &failFinalFlushConn{Conn: c, failing: &failing, failed: &failed,
				closeTakes: 1200 * time.Millisecond, skew: &skew}, nil
		})
		t.Cleanup(tr.CloseIdleConnections)
		logs := &logLines{}
		e, err := New(Config{Token: token, Upstream: target, Boots: &boots{}, Transport: tr, Logf: logs.logf,
			Clock: func() time.Time { return time.Now().Add(time.Duration(skew.Load())) }})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(e.FlushPasses)
		e.settlePasses.slow = -1
		e.proxy.Transport = afterTheEdge{RoundTripper: e.proxy.Transport, trace: func() *httptrace.ClientTrace {
			return &httptrace.ClientTrace{
				WroteRequest: func(info httptrace.WroteRequestInfo) {
					if info.Err == nil {
						failing.Store(true)
					}
				},
			}
		}}
		srv, edgePipe := newPipeServer(11002, false, nil, e)
		t.Cleanup(srv.Close)
		clientTr := &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}
		t.Cleanup(clientTr.CloseIdleConnections)
		req, err := http.NewRequest(http.MethodPost, srv.URL+settlePath,
			io.NopCloser(strings.NewReader(`{"pad":"`+strings.Repeat("a", 5000)+`"}`)))
		if err != nil {
			t.Fatal(err)
		}
		req.ContentLength = -1
		req.Header.Set(TokenHeader, token)
		resp, err := (&http.Client{Transport: clientTr}).Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadGateway {
			t.Fatalf("status = %d, want 502", resp.StatusCode)
		}
		synctest.Wait()
		e.FlushPasses()
		if failed.Load() < 1 {
			t.Fatal("the flush after WroteRequest did not fail")
		}
		if c := e.SettlePassCounts(); c.Passes != 1 || c.Added["gt_1s"] != 1 {
			t.Fatalf("counts = %+v, want one pass with added over 1s", c)
		}
		slowLines := logs.with(settleSlowPrefix)
		if len(slowLines) != 1 {
			t.Fatalf("slow lines = %v, want one", slowLines)
		}
		f := fields(t, slowLines[0])
		if f["write_errors"] != "1" || ms(t, f, "python_ms") != 0 || ms(t, f, "write_ms") < 1200 {
			t.Fatalf("slow line: %v, want write_errors=1 python_ms=0 write_ms>=1200", f)
		}
	})
}

// TestTheCallerIsGoneOnlyIfEveryReadingSaysSo checks that a pass keeps the
// earliest reading of the caller whichever order the readings are kept in:
// a caller that has gone does not come back, so a reading that found it still
// there was made first, even when it was kept after one that found it gone.
func TestTheCallerIsGoneOnlyIfEveryReadingSaysSo(t *testing.T) {
	gone, goneCancel := context.WithCancel(context.Background())
	goneCancel()
	for _, c := range []struct {
		name     string
		readings []context.Context
		wantGone bool
	}{
		{"there, then gone", []context.Context{context.Background(), gone}, false},
		{"gone, then there", []context.Context{gone, context.Background()}, false},
		{"gone at every reading", []context.Context{gone, gone}, true},
		{"there at every reading", []context.Context{context.Background(), context.Background()}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := &passTrace{}
			for _, ctx := range c.readings {
				p.knowCaller(ctx)
			}
			if got := p.callerDoneLoad(); got != c.wantGone {
				t.Fatalf("caller gone = %v, want %v", got, c.wantGone)
			}
		})
	}
}

// brokenSide is Python's side of a tunnel that has broken.
type brokenSide struct{}

func (brokenSide) Read([]byte) (int, error)  { return 0, errors.New("connection reset by Python") }
func (brokenSide) Write([]byte) (int, error) { return 0, errors.New("connection reset by Python") }
func (brokenSide) Close() error              { return nil }

// TestAReadingMadeBeforeThePassEndsIsKeptBeforeItIsCounted checks that a
// reading of the caller another goroutine made before the pass ended is kept
// before the pass is counted. Python's side of a tunnel breaks and its copier
// finds the caller still there; the caller's copier then fails and the proxy
// returns without waiting for the first copier, whose reading is not yet kept.
// The pass is cut: Python broke the tunnel while the caller was there.
func TestAReadingMadeBeforeThePassEndsIsKeptBeforeItIsCounted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		// Python's copier has read the caller as present and is marking the
		// break: its reading is counted in flight and not yet kept.
		read, release := make(chan struct{}), make(chan struct{})
		go p.knowCallerAnd(context.Background(), func() {
			close(read)
			<-release
			p.tunnelBroke = true
		})
		<-read
		p.markCallerWriteFailed()
		counted := make(chan struct{})
		go func() {
			pt.finish(p, context.Background(), true)
			close(counted)
		}()
		synctest.Wait()
		select {
		case <-counted:
			close(release)
			t.Fatal("the pass was counted before the copier's reading of the caller was kept")
		default:
		}
		close(release)
		<-counted
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 {
			t.Fatalf("counts = %+v, want one pass aborted and cut", c)
		}
	})
}

// TestATunnelBreakIsMarkedWhileItsReadingIsInFlight checks that the mark of
// a tunnel break is made after its copier's reading of the caller began and
// while that reading still counts as in flight, so a pass's end that waits
// for the reading sees the mark: with nothing else failed and the proxy
// returned cleanly, the pass is aborted and cut.
func TestATunnelBreakIsMarkedWhileItsReadingIsInFlight(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		newPass := func() *passTrace {
			return &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
				headers: now, status: http.StatusSwitchingProtocols}
		}
		probe := newPass()
		inFlight := -1
		probe.knowCallerAnd(context.Background(), func() {
			probe.callerMu.Lock()
			inFlight = probe.callerReading
			probe.callerMu.Unlock()
		})
		if inFlight != 1 {
			t.Fatalf("readings in flight when marked = %d, want 1", inFlight)
		}
		p := newPass()
		python := &markSeen{Context: context.Background(), p: p}
		side := wrapTunnelBody(brokenSide{}, func() { p.markTunnelBroke(python) })
		_, _ = side.Read(make([]byte, 1))
		if !python.read {
			t.Fatal("the break was marked without a reading of the caller")
		}
		pt.finish(p, context.Background(), false)
		if python.marked {
			t.Fatal("the break was marked before its reading of the caller began")
		}
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 {
			t.Fatalf("counts = %+v, want one pass aborted and cut", c)
		}
	})
}

// markSeen is a caller still there whose reading notes whether the pass's
// tunnel break was already marked when the caller was read. The pass's lock
// is not taken, since a reading holds the reading lock: the break is marked
// on the reading's own goroutine, after it.
type markSeen struct {
	context.Context
	p            *passTrace
	read, marked bool
}

func (m *markSeen) Err() error {
	m.read = true
	m.marked = m.p.tunnelBroke
	return nil
}

// writeFailsLate is a caller whose write fails just after the pass's end
// read it: the flag is set inside that reading, after the flag was read.
type writeFailsLate struct {
	context.Context
	p *passTrace
}

func (w writeFailsLate) Err() error {
	w.p.markCallerWriteFailed()
	return nil
}

// TestACallerWriteFailingAfterThePassEndsIsNotItsOutcome checks that a write
// to the caller that fails once the pass's end has read the caller does not
// make the pass aborted: the caller was read as present, so counting the
// failure would count a cut the edge did not make.
func TestACallerWriteFailingAfterThePassEndsIsNotItsOutcome(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		pt.finish(p, writeFailsLate{Context: context.Background(), p: p}, false)
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 {
			t.Fatalf("counts = %+v, want one pass, neither aborted nor cut", c)
		}
	})
}

// failingWrites is a connection to Python whose writes fail at once, with
// nothing sent.
type failingWrites struct{ net.Conn }

func (failingWrites) Write([]byte) (int, error) { return 0, errors.New("connection reset by Python") }

// TestAFailedWriteTakesTheCallerWhenItFails checks that a request whose
// write on its connection fails, and that Python never answers, takes the
// caller's state when the write failed: Go's transport does not retry a
// fresh connection and reports the failure only after closing it, which here
// takes 1.2 s while the caller leaves at 0.5 s, so the pass is cut. The
// reading is not kept when Python answered all the same (an early answer
// whose copy the caller then left), nor across a retry the caller left
// during.
func TestAFailedWriteTakesTheCallerWhenItFails(t *testing.T) {
	for _, c := range []struct {
		name    string
		answer  bool
		retry   bool
		writer  bool
		flush   bool
		aborted bool
		cut     int64
	}{
		{name: "no answer", cut: 1},
		{name: "a failed writer", writer: true, cut: 1},
		{name: "a failed final flush", flush: true, cut: 1},
		{name: "an early answer", answer: true, aborted: true, cut: 0},
		{name: "a retry", retry: true, cut: 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				p := &passTrace{timer: pt, arrived: time.Now(), forwarded: time.Now()}
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				go func() {
					time.Sleep(500 * time.Millisecond)
					cancel()
				}()
				req, err := http.NewRequestWithContext(context.WithValue(ctx, passKey{}, p), http.MethodPost,
					"http://python.internal"+settlePath, http.NoBody)
				if err != nil {
					t.Fatal(err)
				}
				tr := tracedTransport{base: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					trace := httptrace.ContextClientTrace(r.Context())
					local, remote := net.Pipe()
					defer remote.Close()
					trace.GetConn("python.internal:80")
					var wc *writeTimedConn
					var err error
					if c.flush {
						// WroteRequest reports success; Go's flush of the rest of
						// its buffer then fails on the connection.
						wc = &writeTimedConn{Conn: failingWrites{local}}
						trace.GotConn(httptrace.GotConnInfo{Conn: wc})
						trace.WroteRequest(httptrace.WroteRequestInfo{})
						_, err = wc.Write([]byte("POST"))
						if err == nil {
							t.Fatal("the flush succeeded")
						}
						time.Sleep(1200 * time.Millisecond)
						_ = wc.Close()
						return nil, err
					}
					if c.writer {
						// The headers go out; the incoming body breaks, so the
						// request's writer fails with no failed connection write.
						go func() { _, _ = io.Copy(io.Discard, remote) }()
						wc = &writeTimedConn{Conn: local}
						trace.GotConn(httptrace.GotConnInfo{Conn: wc})
						if _, werr := wc.Write([]byte("POST")); werr != nil {
							t.Error(werr)
						}
						err = errors.New("the request could not be written")
					} else {
						wc = &writeTimedConn{Conn: failingWrites{local}}
						trace.GotConn(httptrace.GotConnInfo{Conn: wc, Reused: c.retry})
						_, err = wc.Write([]byte("POST"))
					}
					trace.WroteRequest(httptrace.WroteRequestInfo{Err: err})
					if c.answer {
						return &http.Response{StatusCode: http.StatusRequestEntityTooLarge, Header: http.Header{}, Body: http.NoBody}, nil
					}
					if c.retry {
						// Go retries a reused connection that took nothing.
						again, there := net.Pipe()
						defer there.Close()
						go func() { _, _ = io.Copy(io.Discard, there) }()
						trace.GetConn("python.internal:80")
						wc = &writeTimedConn{Conn: again}
						trace.GotConn(httptrace.GotConnInfo{Conn: wc})
						if _, err := wc.Write([]byte("POST")); err != nil {
							t.Error(err)
						}
						trace.WroteRequest(httptrace.WroteRequestInfo{})
						<-r.Context().Done()
						return nil, r.Context().Err()
					}
					// Go closes the connection before it reports the failure.
					time.Sleep(1200 * time.Millisecond)
					_ = wc.Close()
					return nil, err
				})}
				resp, err := tr.RoundTrip(req)
				if c.answer {
					if err != nil {
						t.Fatal(err)
					}
					// The caller leaves during the answer's copy.
					<-ctx.Done()
					_ = resp.Body.Close()
				} else if err == nil {
					t.Fatal("the round trip succeeded")
				}
				pt.finish(p, ctx, c.aborted)
				if got := pt.counts(); got.Passes != 1 || got.Cut != c.cut {
					t.Fatalf("counts = %+v, want one pass, %d cut", got, c.cut)
				}
			})
		})
	}
}

// slowFailingBody is Python's answer body whose read fails after a while, as
// Go's transport fails it after closing the connection.
type slowFailingBody struct{ took time.Duration }

func (b slowFailingBody) Read([]byte) (int, error) {
	time.Sleep(b.took)
	return 0, errors.New("malformed chunked encoding")
}

func (slowFailingBody) Close() error { return nil }

// TestAFailedReadOfTheAnswerCountsAsAdded checks that the time inside a
// failed read of Python's answer counts in response_ms, and so in added: the
// edge cannot tell it from its own, and counting it as Python's could
// subtract it twice where the caller's upload overlaps it. The connection
// takes 1.1 s, Python answers early, the caller's upload takes 600 ms more
// and the answer's read fails 900 ms after the headers.
func TestAFailedReadOfTheAnswerCountsAsAdded(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now}
		time.Sleep(1100 * time.Millisecond)
		p.at(func(now time.Time) { p.gotConn = now })
		p.at(func(now time.Time) { p.headers, p.status = now, http.StatusRequestEntityTooLarge })
		b := &passResponseBody{ReadCloser: slowFailingBody{took: 900 * time.Millisecond}, pass: p, ctx: context.Background()}
		if _, err := b.Read(make([]byte, 1)); err == nil {
			t.Fatal("the read succeeded")
		}
		p.mu.Lock()
		p.body = 600 * time.Millisecond
		p.mu.Unlock()
		pt.finish(p, context.Background(), true)
		p.mu.Lock()
		s := p.phasesLocked(p.ended)
		p.mu.Unlock()
		if added := s.total - s.python - s.body; s.python != 0 || s.response != 900*time.Millisecond || added != 1400*time.Millisecond {
			t.Fatalf("python %v, response %v, added %v, want 0, 900ms and 1.4s", s.python, s.response, added)
		}
	})
}

// TestAFailedHijackTakesTheCallerWhenItFails checks that a 101 whose hijack
// fails counts the pass aborted, with the caller as it was when the hijack
// failed, not when the proxy later reached its ErrorHandler.
func TestAFailedHijackTakesTheCallerWhenItFails(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		pw := &passResponseWriter{ResponseWriter: httptest.NewRecorder(), pass: p, ctx: ctx}
		if _, _, err := pw.Hijack(); err == nil {
			t.Fatal("the recorder hijacked")
		}
		// The caller leaves before the proxy's ErrorHandler runs.
		cancel()
		p.markAnswerDropped(ctx)
		pt.finish(p, ctx, false)
		if got := e.PassCounts(); got.Passes != 1 || got.Aborted != 1 || got.Cut != 1 {
			t.Fatalf("counts = %+v, want one aborted pass, cut", got)
		}
	})
}

// TestThePassEndReadsTheCallerBeforeItsEndTime checks that a pass whose
// outcome no earlier read took reads the caller at its end before it takes
// its end time: a caller leaving as the end time is taken did not cause the
// abort, so the pass is cut.
func TestThePassEndReadsTheCallerBeforeItsEndTime(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		var armed atomic.Bool
		clock := func() time.Time {
			if armed.Load() {
				cancel()
			}
			return time.Now()
		}
		pt := newPassTimer((&logLines{}).logf, clock, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusOK}
		armed.Store(true)
		pt.finish(p, ctx, true)
		armed.Store(false)
		if ctx.Err() == nil {
			t.Fatal("the end time was not taken from the timer's clock")
		}
		if got := e.PassCounts(); got.Passes != 1 || got.Aborted != 1 || got.Cut != 1 {
			t.Fatalf("counts = %+v, want one aborted pass, cut", got)
		}
	})
}

// TestARejectedUpgradeTakesTheCallerWhenPythonAnswers checks that a 101 the
// proxy will not switch to takes the caller's state when Python's answer
// returns, before the proxy builds its own answer and reaches its
// ErrorHandler, and that a 101 it switches to does not.
func TestARejectedUpgradeTakesTheCallerWhenPythonAnswers(t *testing.T) {
	for _, c := range []struct {
		name     string
		upgrade  string
		writable bool
		rejected bool
	}{
		{"another protocol", "other", true, true},
		{"an unprintable protocol", "echo\x01", true, true},
		{"a body that cannot be written", "echo", false, true},
		{"the protocol asked for", "ECHO", true, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				// The caller leaves as the pass takes the answer's time: a
				// reading made then would count a pass the proxy already
				// dropped as one its caller left.
				var armed atomic.Bool
				var leave atomic.Pointer[context.CancelFunc]
				clock := func() time.Time {
					if armed.Load() {
						(*leave.Load())()
					}
					return time.Now()
				}
				pt := newPassTimer((&logLines{}).logf, clock, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				now := time.Now()
				p := &passTrace{timer: pt, arrived: now, forwarded: now}
				ctx, cancel := context.WithCancel(context.WithValue(context.Background(), passKey{}, p))
				defer cancel()
				leave.Store(&cancel)
				req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://python.internal"+settlePath, http.NoBody)
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set("Connection", "Upgrade")
				req.Header.Set("Upgrade", "echo")
				var body io.ReadCloser = io.NopCloser(strings.NewReader(""))
				if c.writable {
					a, b := net.Pipe()
					t.Cleanup(func() { _ = a.Close(); _ = b.Close() })
					body = a
				}
				header := http.Header{"Connection": {"Upgrade"}, "Upgrade": {c.upgrade}}
				tr := tracedTransport{base: roundTripFunc(func(*http.Request) (*http.Response, error) {
					return &http.Response{StatusCode: http.StatusSwitchingProtocols, Header: header, Body: body}, nil
				})}
				armed.Store(true)
				if _, err := tr.RoundTrip(req); err != nil {
					t.Fatal(err)
				}
				armed.Store(false)
				if ctx.Err() == nil {
					t.Fatal("the answer's time was not taken from the timer's clock")
				}
				p.callerMu.Lock()
				known := p.callerDoneKnown
				p.callerMu.Unlock()
				if known != c.rejected {
					t.Fatalf("caller taken when Python answered = %v, want %v", known, c.rejected)
				}
				if !c.rejected {
					return
				}
				p.markAnswerDropped(ctx)
				pt.finish(p, ctx, false)
				if got := e.PassCounts(); got.Passes != 1 || got.Aborted != 1 || got.Cut != 1 {
					t.Fatalf("counts = %+v, want one aborted pass, cut", got)
				}
			})
		})
	}
}

// TestAFailedWriterReadsTheCallerFromTheRequestItWasBuiltFor checks that the
// WroteRequest hook reads the caller through the request's Done taken when
// the hooks were built, not by looking it up under the pass's lock at the
// failure, which can wait behind another hook while the caller leaves.
func TestAFailedWriterReadsTheCallerFromTheRequestItWasBuiltFor(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		p := &passTrace{timer: pt, entered: true, arrived: time.Now(), forwarded: time.Now(), reqDone: make(chan struct{})}
		hooks := p.hooks()
		// The pass's field now names a request that has ended; the hooks'
		// request has not.
		gone := make(chan struct{})
		close(gone)
		p.mu.Lock()
		p.reqDone = gone
		p.mu.Unlock()
		hooks.GetConn("python.internal:80")
		hooks.GotConn(httptrace.GotConnInfo{Conn: &writeTimedConn{}})
		hooks.WroteRequest(httptrace.WroteRequestInfo{Err: errors.New("the request could not be written")})
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		pt.finish(p, ctx, false)
		if c := pt.counts(); c.Passes != 1 || c.Cut != 1 {
			t.Fatalf("counts = %+v, want one pass, cut", c)
		}
	})
}

// TestATunnelBreakMarkedAfterThePassEndsIsNotItsOutcome checks that a break
// marked once the pass's end has taken its outcomes (the end read the caller
// as present and no reading was in flight) does not make the pass aborted,
// so it is not counted as a cut the edge made.
func TestATunnelBreakMarkedAfterThePassEndsIsNotItsOutcome(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		var p *passTrace
		// Armed for one call: the end's, which holds the pass's lock when it
		// takes its time.
		var late atomic.Bool
		now := func() time.Time {
			if late.CompareAndSwap(true, false) {
				p.tunnelBroke = true
			}
			return time.Now()
		}
		pt := newPassTimer((&logLines{}).logf, now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		start := time.Now()
		p = &passTrace{timer: pt, entered: true, arrived: start, forwarded: start, gotConn: start, wrote: start,
			headers: start, status: http.StatusSwitchingProtocols}
		late.Store(true)
		pt.finish(p, context.Background(), false)
		if late.Load() || !p.tunnelBroke {
			t.Fatal("the break was not marked while the end took its time")
		}
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 {
			t.Fatalf("counts = %+v, want one pass, neither aborted nor cut", c)
		}
	})
}

// tunnelBreaksDuringEnd is a caller whose reading by the pass's end sees
// Python's side of the tunnel break meanwhile, with the caller gone by then.
type tunnelBreaksDuringEnd struct {
	context.Context
	p         *passTrace
	lateReads *int
}

func (c tunnelBreaksDuringEnd) Err() error {
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	c.p.markTunnelBroke(&countedErr{Context: gone, reads: c.lateReads})
	return nil
}

// countedErr counts the reads of its context's state.
type countedErr struct {
	context.Context
	reads *int
}

func (c *countedErr) Err() error {
	*c.reads++
	return c.Context.Err()
}

// TestATunnelBreakReadAfterTheEndBeganMarksNothing checks that a break whose
// reading of the caller begins once the pass's end has begun its own is not
// the pass's outcome: the end read the caller as present, the caller left,
// and only then did Python's side fail, so the edge cut nothing.
func TestATunnelBreakReadAfterTheEndBeganMarksNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		lateReads := 0
		pt.finish(p, tunnelBreaksDuringEnd{Context: context.Background(), p: p, lateReads: &lateReads}, false)
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 0 || c.Cut != 0 {
			t.Fatalf("counts = %+v, want one pass, neither aborted nor cut", c)
		}
		// A reading begun after the end began is not made at all, so it
		// never waits on a context.
		if lateReads != 0 {
			t.Fatalf("the late reading read its context %d times, want none", lateReads)
		}
	})
}

// TestAPythonSideBreakIsReadByTheCallersContext checks that a failure on
// Python's side of a tunnel reads the caller by its request's context, not
// by a failed write on the caller's side, which cannot be ordered against
// it: with the caller's request still live, the break is the edge's, and
// the pass is aborted and cut.
func TestAPythonSideBreakIsReadByTheCallersContext(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		p.markCallerWriteFailed()
		p.markTunnelBroke(context.Background())
		pt.finish(p, context.Background(), false)
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 {
			t.Fatalf("counts = %+v, want one pass, aborted and cut", c)
		}
	})
}

// TestACallerFailingDuringAMarkDoesNotChangeItsReading checks that a
// reading of the caller is made before its mark: a caller whose write fails
// while Python's copier marks the break, its reading made and not yet kept,
// does not make that reading gone. Python broke the tunnel while the caller
// was there, so the pass is aborted and cut.
func TestACallerFailingDuringAMarkDoesNotChangeItsReading(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		now := time.Now()
		p := &passTrace{timer: pt, entered: true, arrived: now, forwarded: now, gotConn: now, wrote: now,
			headers: now, status: http.StatusSwitchingProtocols}
		// The mark runs once the reading is counted and made: the caller's
		// write then fails, before the reading is kept.
		p.knowCallerAnd(context.Background(), func() {
			p.markCallerWriteFailed()
			p.tunnelBroke = true
		})
		pt.finish(p, context.Background(), false)
		if c := pt.counts(); c.Passes != 1 || c.Aborted != 1 || c.Cut != 1 {
			t.Fatalf("counts = %+v, want one pass, aborted and cut", c)
		}
	})
}

// brokenUpload is a caller's request body that fails partway.
type brokenUpload struct{}

func (brokenUpload) Read([]byte) (int, error) { return 0, errors.New("malformed chunk footer") }
func (brokenUpload) Close() error             { return nil }

// TestAFailedReadOfTheCallersBodyReadsTheCaller checks that a read of the
// incoming request's body that fails takes the caller's state as a failed
// write of the request does: with the caller there at the failure, a pass
// Python never answered is cut even if the caller leaves before Go's
// transport reports the failed write (it flushes what it has first); with
// the caller gone at the failure, it is not. For a pass Python answered the
// failure's reading is not kept, so a caller that then breaks the delivery
// of the answer is not counted as cut. The failure itself does not make the
// pass aborted.
func TestAFailedReadOfTheCallersBodyReadsTheCaller(t *testing.T) {
	for _, c := range []struct {
		name         string
		leftFirst    bool
		answered     bool
		broke        bool
		aborted, cut int64
	}{
		{name: "caller there, no answer", cut: 1},
		{name: "caller gone, no answer", leftFirst: true, cut: 0},
		{name: "caller there, answered", answered: true, cut: 0},
		{name: "caller there, answered, then broke the delivery", answered: true, broke: true, aborted: 1, cut: 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				pt := newSettlePassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				// The pass starts as the edge starts it, wrapping the body.
				r := httptest.NewRequest(http.MethodPost, settlePath, brokenUpload{}).WithContext(ctx)
				p := pt.start(r)
				if p == nil {
					t.Fatal("the timer did not time the settle")
				}
				p.entered, p.forwarded, p.reqDone = true, time.Now(), ctx.Done()
				body := r.Body
				hooks := p.hooks()
				hooks.GetConn("python.internal:80")
				hooks.GotConn(httptrace.GotConnInfo{Conn: &writeTimedConn{}})
				if c.leftFirst {
					cancel()
				}
				if _, err := body.Read(make([]byte, 1)); err == nil {
					t.Fatal("the read succeeded")
				}
				// The caller leaves while the transport flushes; then it
				// reports the failed write.
				cancel()
				hooks.WroteRequest(httptrace.WroteRequestInfo{Err: errors.New("the request could not be written")})
				if c.answered {
					p.mu.Lock()
					p.headers, p.status = time.Now(), http.StatusRequestEntityTooLarge
					p.mu.Unlock()
				}
				if c.broke {
					// The caller then fails the copy of Python's answer.
					p.markCallerWriteFailed()
				}
				pt.finish(p, ctx, c.broke)
				if got := pt.counts(); got.Passes != 1 || got.Aborted != c.aborted || got.Cut != c.cut {
					t.Fatalf("counts = %+v, want one pass, %d aborted, %d cut", got, c.aborted, c.cut)
				}
			})
		})
	}
}

// TestAFailedWriteAfterTheCallerLeftIsNotCut checks that a failed write to
// Python reads the caller through the request's Done: a caller that had gone
// before the write failed, with no answer from Python, leaves the pass uncut,
// whether the connection's write or the request's writer failed.
func TestAFailedWriteAfterTheCallerLeftIsNotCut(t *testing.T) {
	for _, conn := range []bool{true, false} {
		t.Run(fmt.Sprintf("connection=%v", conn), func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				pt := newPassTimer((&logLines{}).logf, time.Now, "0123456789abcdef", 0, time.Minute)
				e := &Edge{passes: pt}
				t.Cleanup(e.FlushPasses)
				ctx, cancel := context.WithCancel(context.Background())
				p := &passTrace{timer: pt, entered: true, arrived: time.Now(), forwarded: time.Now(), reqDone: ctx.Done()}
				hooks := p.hooks()
				local, remote := net.Pipe()
				defer remote.Close()
				hooks.GetConn("python.internal:80")
				held := &heldWrite{Conn: local, entered: make(chan struct{}), release: make(chan struct{})}
				wc := &writeTimedConn{Conn: held}
				hooks.GotConn(httptrace.GotConnInfo{Conn: wc})
				err := errors.New("the request could not be written")
				if conn {
					// The caller leaves while the connection's write is in
					// flight; the write then fails.
					wrote := make(chan error)
					go func() {
						_, err := wc.Write([]byte("POST"))
						wrote <- err
					}()
					<-held.entered
					cancel()
					close(held.release)
					err = <-wrote
				} else {
					cancel()
				}
				hooks.WroteRequest(httptrace.WroteRequestInfo{Err: err})
				pt.finish(p, ctx, false)
				if c := pt.counts(); c.Passes != 1 || c.Cut != 0 {
					t.Fatalf("counts = %+v, want one pass, not cut", c)
				}
			})
		})
	}
}

// heldWrite is a connection whose write waits for release, then fails.
type heldWrite struct {
	net.Conn
	entered, release chan struct{}
}

func (h *heldWrite) Write([]byte) (int, error) {
	close(h.entered)
	<-h.release
	return 0, errors.New("connection reset by Python")
}
