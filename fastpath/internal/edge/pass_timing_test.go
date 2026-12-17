package edge

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/textproto"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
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
	slowPrefix   = "fastpath edge pass slow: "
	countsPrefix = "fastpath edge pass: "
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
	transport := &http.Transport{DisableCompression: true, MaxIdleConnsPerHost: 16,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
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
		}}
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
	e, err := New(Config{Token: token, Upstream: target, Boots: h.boots, BootWait: 200 * time.Millisecond,
		Clock: func() time.Time { return h.now }, Transport: transport, Logf: logf})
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
		name string
		late bool
	}{{"on time", false}, {"the write marked late", true}} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, logs := newTimedHarness(t, timedOpts{})
				h.edge.passes.slow = 0
				wait := fromTheWritesEnd(t, h, c.late)
				h.respond = func(w http.ResponseWriter) {
					wait()
					w.Header().Set("Link", "</x>; rel=preload")
					w.WriteHeader(http.StatusEarlyHints)
					time.Sleep(200 * time.Millisecond)
					w.Header().Del("Link")
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusPaymentRequired)
					_, _ = w.Write([]byte(`{"error":{"code":402}}`))
				}
				var hints atomic.Int32
				trace := &httptrace.ClientTrace{Got1xxResponse: func(code int, _ textproto.MIMEHeader) error {
					if code == http.StatusEarlyHints {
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
					t.Fatalf("the 103 or the 402 did not reach the caller: hints=%d status=%d", hints.Load(), resp.StatusCode)
				}
				f := fields(t, logs.with(slowPrefix)[0])
				if f["phase"] != PassPhasePython || ms(t, f, "python_ms") != 200 {
					t.Fatalf("Python's time after its 1xx: %v", f)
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
		// FlushPasses returns once every line is written, the counts last.
		if got := logs.with(slowPrefix); len(got) != 2 {
			t.Fatalf("slow lines: %v", got)
		}
		counts := logs.with(countsPrefix)
		if len(counts) != 1 || fields(t, counts[0])["passes"] != "2" || !strings.HasPrefix(logs.last(), countsPrefix) {
			t.Fatalf("the last period's counts: %v", logs.all())
		}
		// A pass after it is still counted; its line is dropped.
		h.authorize(t)
		synctest.Wait()
		if c := h.edge.PassCounts(); c.Passes != 3 || c.Dropped != 1 {
			t.Fatalf("counts: %+v", c)
		}
		h.edge.FlushPasses() // once is enough; again is nothing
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
		pt := newPassTimer(logs.logf, time.Minute)
		e := &Edge{passes: pt}
		t.Cleanup(e.FlushPasses)
		pt.slow = time.Hour // no slow lines
		t0 := time.Now()
		pass := func(at time.Duration) *passTrace {
			i := t0.Add(at)
			return &passTrace{arrived: i, forwarded: i, gotConn: i, wrote: i, headers: i, reused: true, wasIdle: true}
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
		upstream, _ := url.Parse(h.upstream.URL)
		edgeHost, _ := url.Parse(h.server.URL)
		for _, line := range append(logs.with(slowPrefix), logs.with(countsPrefix)...) {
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
		// The counts are not held: a flush that gives the writer up is done
		// as soon as it has logged them.
		held := func(format string, args ...any) {
			if !strings.HasPrefix(fmt.Sprintf(format, args...), countsPrefix) {
				<-release
			}
			logs.logf(format, args...)
		}
		pt := newPassTimer(held, time.Hour)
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
		if got := logs.with(slowPrefix); len(got) != 5 || !strings.HasPrefix(logs.last(), countsPrefix) {
			t.Fatalf("after the flush: %v", logs.all())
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
	// tlsStartDelay holds the TLSHandshakeStart hook that long, as a
	// handshake goroutine scheduled late does.
	tlsStartDelay time.Duration
}

func (d delayedHeaderHandoff) RoundTrip(r *http.Request) (*http.Response, error) {
	trace := &httptrace.ClientTrace{}
	if d.wroteAfter != nil {
		trace.WroteRequest = func(httptrace.WroteRequestInfo) {
			select {
			case <-d.wroteAfter:
			case <-r.Context().Done():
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
