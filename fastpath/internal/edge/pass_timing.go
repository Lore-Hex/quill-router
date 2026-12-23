package edge

import (
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/textproto"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/net/http/httpguts"
)

// The pass's timing: the decide path tells a pass's time at the edge apart
// up to its forwarding (edgeMarks, slowPhase), and this tells apart the
// rest, the proxy's way to Python and back, read from net/http/httptrace.
// Every authorize, every settle and every heartbeat passed to Python with
// the internal token is timed, each on its own timer, in five phases that
// follow one another from its arrival at the handler to its answer written
// back:
//
//   - edge: the arrival to the forwarding (the body's read, the boot check
//     and the decide path, which count their own slow passes);
//   - conn: the forwarding to a connection to Python;
//   - write: the connection to the end of sending the request (the later of
//     WroteRequest and the return of the last Write on that connection before
//     Python's final response headers);
//   - python: that end to Python's final response headers, less the time the
//     edge spent forwarding a 1xx answer to the caller meanwhile;
//   - response: those headers to the answer written back, or to the proxy's
//     abort when the copy broke off (the caller hung up, or Python's answer
//     stopped short), plus that 1xx forwarding.
//
// Go's transport reports WroteRequest before flushing the tail of its write
// buffer to the connection. NewTransport wraps each HTTP/1.1 connection
// (above TLS for HTTPS, directly for plain HTTP) so the pass sees when the
// transport's own writes return while TLS's internal records never pass the
// wrapper. On HTTP/1.1 a connection carries one request at a time, so those
// writes belong to this pass and a blocked final flush stays in write and
// added rather than python.
//
// A phase whose end never came (Python not reached, a write that failed,
// no answer) takes the rest of the time, so the phases add up to the total.
// A connection is idle (taken from the pool, with how long it sat there),
// handed (given over as another pass put it back, freed or freshly dialed:
// this pass found no idle one and waited), new (this pass's own dial), or
// none. The DNS, dial and TLS times are this pass's own dial's, if it made
// one: they break down a new connection's conn phase; on an idle or handed
// line they are a dial that lost the race (kept for the pool); on a none
// line, a dial that failed or was cut short; a dial still running when the
// pass ended reads 0.
//
// A pass slower than SlowPass (or SlowSettlePass for a settle, or
// SlowHeartbeatPass for a heartbeat) in all gets one line of its phases, at
// most SlowPassLines a period, including body_ms: the time spent inside reads
// of the incoming request's body, which is the caller's and is subtracted with
// python from added. Each period's counts are one line, written when the first
// pass after the period ends, and the last period's by FlushPasses; so a quiet
// node writes no period counts line. Each timer also keeps its running totals
// since the process started: Run writes them whole at once when its writer
// starts and then every minute whether or not any pass came (last=0), and
// FlushPasses writes them once more at shutdown (last=1), after which that
// timer writes no totals line. The slow and period
// lines are handed to one writer goroutine per timer through a bounded queue,
// so a slow log never holds a pass. A slow line the full queue cannot take is
// counted (dropped); a counts line that cannot be queued is not lost, and
// instead its period's tally stays and merges into the next period's (with
// seconds spanning both) so every pass reaches some written counts line. The
// reverse proxy's own error log also writes through a bounded queue
// (proxyErrorLog) so no request waits on a log write. No pass line carries a
// body, an id, a key, a path or an address.

const (
	// SlowPass is the time in all, from the arrival, past which an authorize
	// pass's phases are logged: Python answers an authorize in tens of
	// milliseconds, so a pass over it spent its time somewhere to look at.
	SlowPass = 500 * time.Millisecond
	// SlowSettlePass is the time in all, from the arrival, past which a
	// settle pass's phases are logged.
	SlowSettlePass = time.Second
	// SlowHeartbeatPass is the time in all, from the arrival, past which a
	// heartbeat pass's phases are logged.
	SlowHeartbeatPass = time.Second
	// SlowPassLines bounds a period's slow-pass lines; past it a slow pass
	// is counted (unlogged) in the period's counts.
	SlowPassLines = 30
	// passQueue is how many lines wait for the writer before more are
	// dropped: two periods' slow lines and their counts.
	passQueue = 2*SlowPassLines + 4
	// proxyErrorQueue is how many reverse proxy error lines wait for the
	// writer before more are dropped.
	proxyErrorQueue = 64
	// proxyErrorDroppedPrefix starts the line written when dropped reverse
	// proxy error lines are reported.
	proxyErrorDroppedPrefix = "fastpath edge proxy error: dropped="

	passTotalPrefix          = "fastpath edge pass total: "
	settlePassTotalPrefix    = "fastpath edge settle pass total: "
	heartbeatPassTotalPrefix = "fastpath edge heartbeat pass total: "
)

// The phases of a pass, in order; a slow pass is counted under the one it
// spent the most time in (of phases that took the same time, the earlier).
const (
	PassPhaseEdge     = "edge"
	PassPhaseConn     = "conn"
	PassPhaseWrite    = "write"
	PassPhasePython   = "python"
	PassPhaseResponse = "response"
)

// The connections a pass can have had (GotConnInfo).
const (
	PassConnIdle   = "idle"
	PassConnHanded = "handed"
	PassConnNew    = "new"
	PassConnNone   = "none"
)

// passKey carries a pass's trace in the proxied request's context, for the
// transport to attach its hooks to.
type passKey struct{}

// NewTransport returns the edge's HTTP/1.1 upstream transport, wrapping each
// connection so pass timing sees when the transport's writes return. Plain
// HTTP wraps the dialed connection; HTTPS dials and completes the TLS
// handshake itself and wraps the resulting *tls.Conn above TLS so TLS's own
// records never pass the wrapper. When dial is nil, it uses a 5-second
// net.Dialer.
func NewTransport(dial func(context.Context, string, string) (net.Conn, error)) *http.Transport {
	if dial == nil {
		dial = (&net.Dialer{Timeout: 5 * time.Second}).DialContext
	}
	// Python's bytes as they are: no compression negotiated on the
	// enclave's behalf, so its response headers and body pass unchanged.
	// Custom dialers without ForceAttemptHTTP2 and http/1.1-only ALPN keep
	// HTTP/1.1, one request at a time on a connection, so writes on that
	// connection belong to the active pass.
	tr := &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			c, err := dial(ctx, network, addr)
			if err != nil || c == nil {
				return c, err
			}
			if cw, ok := c.(closeWriter); ok {
				return &writeTimedCloseWriteConn{
					writeTimedConn: writeTimedConn{Conn: c},
					cw:             cw,
				}, nil
			}
			return &writeTimedConn{Conn: c}, nil
		},
		TLSHandshakeTimeout: 10 * time.Second,
		DisableCompression:  true,
		MaxIdleConnsPerHost: 256,
		IdleConnTimeout:     90 * time.Second,
	}
	tr.DialTLSContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		c, err := dial(ctx, network, addr)
		if err != nil || c == nil {
			return c, err
		}
		cfg := &tls.Config{}
		if tr.TLSClientConfig != nil {
			cfg = tr.TLSClientConfig.Clone()
		}
		if cfg.ServerName == "" {
			host, _, err := net.SplitHostPort(addr)
			if err != nil {
				_ = c.Close()
				return nil, err
			}
			cfg.ServerName = host
		}
		// As main's transport: no ALPN unless the config names protocols, and
		// never h2, which this transport does not speak.
		cfg.NextProtos = slices.DeleteFunc(slices.Clone(cfg.NextProtos), func(p string) bool { return p == "h2" })
		if len(cfg.NextProtos) == 0 || ctx.Value(websocketKey{}) != nil {
			cfg.NextProtos = nil
		}
		tlsConn := tls.Client(c, cfg)
		trace := httptrace.ContextClientTrace(ctx)
		if trace != nil && trace.TLSHandshakeStart != nil {
			trace.TLSHandshakeStart()
		}
		hsCtx := ctx
		if d := tr.TLSHandshakeTimeout; d > 0 {
			var cancel context.CancelFunc
			hsCtx, cancel = context.WithTimeout(ctx, d)
			defer cancel()
		}
		if err := tlsConn.HandshakeContext(hsCtx); err != nil {
			_ = c.Close()
			if trace != nil && trace.TLSHandshakeDone != nil {
				trace.TLSHandshakeDone(tls.ConnectionState{}, err)
			}
			return nil, err
		}
		cs := tlsConn.ConnectionState()
		if trace != nil && trace.TLSHandshakeDone != nil {
			trace.TLSHandshakeDone(cs, nil)
		}
		return &writeTimedTLSConn{
			writeTimedConn: writeTimedConn{Conn: tlsConn},
			tls:            tlsConn,
		}, nil
	}
	return tr
}

// writeTimedConn wraps an HTTP/1.1 connection so pass timing records when
// each Write from the transport returns, including the final buffer flush
// after WroteRequest.
type writeTimedConn struct {
	net.Conn
	mu      sync.Mutex
	pass    *passTrace
	attempt uint64
}

func (c *writeTimedConn) NetConn() net.Conn { return c.Conn }

func (c *writeTimedConn) bind(p *passTrace, attempt uint64) {
	c.mu.Lock()
	c.pass = p
	c.attempt = attempt
	c.mu.Unlock()
}

func (c *writeTimedConn) unbind(p *passTrace) {
	c.mu.Lock()
	if c.pass == p {
		c.pass = nil
		c.attempt = 0
	}
	c.mu.Unlock()
}

func (c *writeTimedConn) Write(p []byte) (int, error) {
	c.mu.Lock()
	pass, attempt := c.pass, c.attempt
	var done <-chan struct{}
	if pass != nil {
		var ok bool
		if ok, done = pass.beginConnWrite(attempt); !ok {
			pass = nil
		}
	}
	c.mu.Unlock()
	n, err := c.Conn.Write(p)
	if pass != nil {
		gone := err != nil && (pass.callerWriteFailed.Load() || isClosed(done))
		pass.endConnWrite(attempt, pass.now(), err != nil, gone)
	}
	return n, err
}

type closeWriter interface {
	CloseWrite() error
}

// A 101 tunnel is copied by the proxy itself, which drops the copies'
// errors, so each side of a timed pass's tunnel is wrapped to see them. A
// read's io.EOF is that side's end, and a failure after the proxy closed the
// side is the proxy's own close, so neither counts. Each wrapper has the
// methods of what it wraps, so the proxy copies and half-closes as on main.
type tunnelEnd struct {
	closed atomic.Bool
	broke  func()
}

func (t *tunnelEnd) saw(err error, read bool) {
	if err != nil && !(read && err == io.EOF) && !t.closed.Load() {
		t.broke()
	}
}

// tunnelBody is Python's side: the 101 answer's body.
type tunnelBody struct {
	io.ReadWriteCloser
	end tunnelEnd
}

func (b *tunnelBody) Read(p []byte) (int, error) {
	n, err := b.ReadWriteCloser.Read(p)
	b.end.saw(err, true)
	return n, err
}

func (b *tunnelBody) Write(p []byte) (int, error) {
	n, err := b.ReadWriteCloser.Write(p)
	b.end.saw(err, false)
	return n, err
}

func (b *tunnelBody) Close() error {
	b.end.closed.Store(true)
	return b.ReadWriteCloser.Close()
}

// tunnelConn is the caller's side: the hijacked connection.
type tunnelConn struct {
	net.Conn
	end tunnelEnd
}

func (c *tunnelConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	c.end.saw(err, true)
	return n, err
}

func (c *tunnelConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	c.end.saw(err, false)
	return n, err
}

func (c *tunnelConn) Close() error {
	c.end.closed.Store(true)
	return c.Conn.Close()
}

type tunnelCloseWriteBody struct{ *tunnelBody }

// A failed half-close breaks the tunnel; one the side cannot do is its end.
func (b tunnelCloseWriteBody) CloseWrite() error {
	err := b.ReadWriteCloser.(closeWriter).CloseWrite()
	if !errors.Is(err, http.ErrNotSupported) {
		b.end.saw(err, false)
	}
	return err
}

type tunnelCloseWriteConn struct{ *tunnelConn }

func (c tunnelCloseWriteConn) CloseWrite() error {
	err := c.Conn.(closeWriter).CloseWrite()
	if !errors.Is(err, http.ErrNotSupported) {
		c.end.saw(err, false)
	}
	return err
}

func wrapTunnelBody(b io.ReadWriteCloser, broke func()) io.ReadWriteCloser {
	t := &tunnelBody{ReadWriteCloser: b, end: tunnelEnd{broke: broke}}
	if _, ok := b.(closeWriter); ok {
		return tunnelCloseWriteBody{t}
	}
	return t
}

func wrapTunnelConn(c net.Conn, broke func()) net.Conn {
	t := &tunnelConn{Conn: c, end: tunnelEnd{broke: broke}}
	if _, ok := c.(closeWriter); ok {
		return tunnelCloseWriteConn{t}
	}
	return t
}

// writeTimedCloseWriteConn forwards CloseWrite when the wrapped connection
// supports half-close (such as *net.TCPConn), while connections without
// CloseWrite use writeTimedConn directly so they expose no CloseWrite method.
type writeTimedCloseWriteConn struct {
	writeTimedConn
	cw closeWriter
}

func (c *writeTimedCloseWriteConn) CloseWrite() error {
	return c.cw.CloseWrite()
}

// writeTimedTLSConn wraps a *tls.Conn above TLS so TLS's own records never
// pass writeTimedConn while ConnectionState and CloseWrite stay reachable on
// the conn.
type writeTimedTLSConn struct {
	writeTimedConn
	tls *tls.Conn
}

func (c *writeTimedTLSConn) ConnectionState() tls.ConnectionState {
	return c.tls.ConnectionState()
}

func (c *writeTimedTLSConn) CloseWrite() error {
	return c.tls.CloseWrite()
}

func unwrapWriteTimedConn(c net.Conn) *writeTimedConn {
	switch c := c.(type) {
	case *writeTimedConn:
		return c
	case *writeTimedCloseWriteConn:
		return &c.writeTimedConn
	case *writeTimedTLSConn:
		return &c.writeTimedConn
	}
	return nil
}

// passTrace is one pass's instants. The hooks of a dial can run after the
// pass has ended (a dial the transport keeps for its pool), so every field
// is read and written under mu.
type passTrace struct {
	timer                     *passTimer
	mu                        sync.Mutex
	entered                   bool
	arrived, forwarded        time.Time
	gotConn                   time.Time
	dnsStart, dnsDone         time.Time
	connectStart, connectDone time.Time
	tlsStart, tlsDone         time.Time
	wrote, headers            time.Time
	// interims are the spans in which the proxy forwarded Python's interim
	// (1xx) answers to the caller, interimFrom the start of one in progress:
	// Python's phase leaves them out. Only the first maxInterims are kept, so
	// an answer with many interims cannot grow the pass or the scan of it
	// without bound; forwarding any later one counts as Python's, which can
	// understate added but never overstates it.
	interimFrom time.Time
	interims    []interval
	// reqDone is the outbound request's context's Done while RoundTrip is
	// running, so writes that begin after cancellation are not recorded as the
	// request's write. It is fetched before the pass's lock is taken and only
	// polled under it: a context's Err can wait on a cancellation under way,
	// which would hold up the pass and the connection's writes. conn, lastWrite, activeWrites and attempt track writes on the
	// pass's current HTTP/1.1 connection until the final response headers are
	// read so the final flush after WroteRequest lands in write rather than
	// python, and a retry resets the earlier attempt's connection and writes.
	reqDone      <-chan struct{}
	conn         *writeTimedConn
	lastWrite    time.Time
	activeWrites int
	attempt      uint64
	// reused, wasIdle and idle are the connection's (GotConnInfo).
	reused, wasIdle bool
	idle            time.Duration
	// The errors of this pass's own dial and of its write: a dial over
	// several addresses can fail on one and connect on another.
	// priorWriteErrors snapshots writeErrors at the start of an attempt so
	// a retried attempt's header-before-WroteRequest race is not masked by an
	// earlier attempt's failed write.
	dnsErrors, connectErrors, tlsErrors, writeErrors int
	priorWriteErrors                                 int
	// writeFailed is whether the attempt's request failed to be written:
	// WroteRequest said so, or a write on its connection failed, as the
	// flush after WroteRequest can.
	writeFailed bool
	// status is Python's; 0 when no answer came.
	status int
	// body is the time spent inside completed reads of the incoming request's
	// body; readingSince marks an active read that has not yet returned; ended
	// caps any read that completes after the pass ended.
	body         time.Duration
	readingSince time.Time
	// callerDone is whether the caller had gone when the pass's outcome was
	// first known; callerDoneKnown is whether any outcome has read it.
	// Each outcome reads the caller's state with no lock held and then keeps
	// it under callerMu. A caller that has gone does not come back, so the
	// earliest reading is "still there" if any reading is: the pass keeps
	// "gone" only while every reading kept says so, whichever order the
	// readings are kept in. callerReading counts readings made and not yet
	// kept: the pass's end waits for them (callerKept is signalled when the
	// count falls to zero), so no reading made before it is lost.
	callerMu        sync.Mutex
	callerDone      bool
	callerDoneKnown bool
	callerReading   int
	callerKept      *sync.Cond
	// ending is set when the pass's end begins its reading of the caller: a
	// reading begun after that is neither made nor marked (see readCaller).
	ending bool
	// callerWriteFailed is whether a write to the caller failed: the
	// caller's own failure, so it counts as gone. A reading loads it with
	// the request's context.
	callerWriteFailed atomic.Bool
	// tunnelBroke is a 101 tunnel's failed read or write on Python's side;
	// answerDropped is Python's answer that the proxy dropped for one of its
	// own.
	tunnelBroke, answerDropped bool
	ended                      time.Time
	// connWriteFailRead is whether the attempt's write failed, on its
	// connection or as WroteRequest reported, and connWriteFailGone whether
	// the caller had gone then (see endConnWrite and keepWriteFailLocked).
	connWriteFailRead, connWriteFailGone bool
}

// timedBody sums the time spent inside reads of the incoming request's body
// on its pass's trace, so waiting on the caller is not charged to the edge.
type timedBody struct {
	io.ReadCloser
	pass *passTrace
	// ctx is the caller's request's context, read when a read of the body
	// fails.
	ctx context.Context
}

func (b *timedBody) Read(p []byte) (int, error) {
	b.pass.mu.Lock()
	started := b.pass.now()
	if b.pass.ended.IsZero() {
		b.pass.readingSince = started
	}
	b.pass.mu.Unlock()
	defer func() {
		b.pass.mu.Lock()
		now := b.pass.now()
		if !b.pass.ended.IsZero() && now.After(b.pass.ended) {
			now = b.pass.ended
		}
		if took := span(started, now); took > 0 {
			b.pass.body += took
		}
		if b.pass.readingSince.Equal(started) {
			b.pass.readingSince = time.Time{}
		}
		b.pass.mu.Unlock()
	}()
	n, err := b.ReadCloser.Read(p)
	if err != nil && err != io.EOF {
		// A failed read of the body fails the request's write to Python, so
		// it takes the caller's state as a failed write does: kept for a
		// request Python never answers, the first failure's. Go's transport
		// may flush what it has before it reports the failure, and the caller
		// can leave meanwhile.
		gone := b.pass.callerWriteFailed.Load() || (b.ctx != nil && b.ctx.Err() != nil)
		b.pass.mu.Lock()
		b.pass.keepWriteFailLocked(gone)
		b.pass.mu.Unlock()
	}
	return n, err
}

// passResponseBody wraps Python's response body on a timed pass so the
// caller's state is read as soon as a read of Python's body fails. A body
// shorter than its declared length is such a failure: the transport ends it
// with io.ErrUnexpectedEOF (net/http's body.readLocked).
type passResponseBody struct {
	io.ReadCloser
	pass *passTrace
	ctx  context.Context
}

func (b *passResponseBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if err != nil && err != io.EOF {
		b.pass.sampleCallerDone(b.ctx)
	}
	return n, err
}

func (p *passTrace) now() time.Time {
	if p != nil && p.timer != nil {
		return p.timer.now()
	}
	return time.Now()
}

// isClosed is whether done is closed, without waiting; a nil done never is.
func isClosed(done <-chan struct{}) bool {
	select {
	case <-done:
		return true
	default:
		return false
	}
}

// beginConnWrite counts a write on the pass's connection as the request's
// when it is, and gives the request's Done for reading the caller should the
// write fail.
func (p *passTrace) beginConnWrite(attempt uint64) (bool, <-chan struct{}) {
	p.mu.Lock()
	defer p.mu.Unlock()
	// A write from an earlier attempt, or one that begins after the request's
	// context is done or after final headers have been read, does not belong
	// to sending this request.
	if p.attempt != attempt || !p.headers.IsZero() || isClosed(p.reqDone) {
		return false, nil
	}
	p.activeWrites++
	return true, p.reqDone
}

// endConnWrite ends a write beginConnWrite counted. A failed one is the
// attempt's failed write, and the caller's state when it failed (gone, read
// before now was taken and before the lock) is kept for the attempt: Go's
// transport reports the failure only after closing the connection, and the
// pass's outcome is known now if no later attempt begins.
func (p *passTrace) endConnWrite(attempt uint64, now time.Time, failed, gone bool) {
	p.mu.Lock()
	if p.attempt == attempt {
		p.activeWrites--
		if failed {
			p.failWriteLocked()
			p.keepWriteFailLocked(gone)
		}
		if !p.headers.IsZero() && now.After(p.headers) {
			now = p.headers
		}
		if now.After(p.lastWrite) {
			p.lastWrite = now
		}
	}
	p.mu.Unlock()
}

// keepWriteFailLocked keeps the caller's state at the attempt's first
// failed write: gone, read before the time was taken and before the lock.
func (p *passTrace) keepWriteFailLocked(gone bool) {
	if !p.connWriteFailRead {
		p.connWriteFailRead, p.connWriteFailGone = true, gone
	}
}

// failWriteLocked counts the attempt's failed write once, whether
// WroteRequest or the connection told of it first.
func (p *passTrace) failWriteLocked() {
	if !p.writeFailed {
		p.writeFailed = true
		p.writeErrors++
	}
}

func (p *passTrace) unbindConn() {
	p.mu.Lock()
	wc := p.conn
	p.mu.Unlock()
	if wc != nil {
		wc.unbind(p)
	}
}

func (p *passTrace) markCallerWriteFailed() {
	p.callerWriteFailed.Store(true)
}

// knowCaller reads the caller's state at one of the pass's outcomes: whether
// a write to the caller failed or its request's context is done. The reading
// is made with no lock held, so it is not held back behind other work on the
// pass. The earliest reading is the one the pass keeps (see callerDone).
func (p *passTrace) knowCaller(ctx context.Context) {
	p.readCaller(ctx, nil, false, false)
}

// knowCallerAnd reads the caller as knowCaller does, then, while the
// reading is still counted in flight, runs mark (if not nil) under p.mu, so
// a pass's end that waits for the reading also sees the outcome it marks.
func (p *passTrace) knowCallerAnd(ctx context.Context, mark func()) {
	p.readCaller(ctx, mark, false, false)
}

// readCaller makes one reading of the caller and keeps it. An outcome whose
// reading begins once the pass's end has begun its own is not the pass's: it
// is neither read nor marked. contextOnly reads the caller by its request's
// context alone. The reading is counted in flight first, so the end, which
// waits for the readings in flight, sees each reading begun before it.
func (p *passTrace) readCaller(ctx context.Context, mark func(), contextOnly, end bool) {
	p.callerMu.Lock()
	if p.ending && !end {
		p.callerMu.Unlock()
		return
	}
	p.callerReading++
	p.callerMu.Unlock()
	gone := (!contextOnly && p.callerWriteFailed.Load()) || (ctx != nil && ctx.Err() != nil)
	if mark != nil {
		p.mu.Lock()
		mark()
		p.mu.Unlock()
	}
	p.callerMu.Lock()
	p.keepReadingLocked(gone)
	p.callerReading--
	if p.callerReading == 0 && p.callerKept != nil {
		p.callerKept.Broadcast()
	}
	p.callerMu.Unlock()
}

// keepReadingLocked keeps one reading of the caller (see callerDone).
func (p *passTrace) keepReadingLocked(gone bool) {
	if p.callerDoneKnown {
		p.callerDone = p.callerDone && gone
	} else {
		p.callerDone, p.callerDoneKnown = gone, true
	}
}

// awaitCallerReadings waits until every reading of the caller made so far
// is kept, as the pass's end does before it counts the pass: a reading made
// on another goroutine (a tunnel's copier) is then never lost behind it.
func (p *passTrace) awaitCallerReadings() {
	p.callerMu.Lock()
	for p.callerReading > 0 {
		if p.callerKept == nil {
			p.callerKept = sync.NewCond(&p.callerMu)
		}
		p.callerKept.Wait()
	}
	p.callerMu.Unlock()
}

// knowUpgradeRejected reads the caller once a 101 that the proxy will drop is
// certain: Python's answer names another protocol than the one asked for, or
// its body (Python's own, or a comparison's tap of it) cannot be written to.
func (p *passTrace) knowUpgradeRejected(req *http.Request, resp *http.Response) {
	if resp.StatusCode != http.StatusSwitchingProtocols {
		return
	}
	if _, ok := resp.Body.(io.ReadWriteCloser); ok && upgradeAccepted(req.Header, resp.Header) {
		return
	}
	p.knowCaller(req.Context())
}

// markTunnelBroke records a failure on Python's side of a 101 tunnel, and
// the caller's state then, when the pass's outcome is known.
//
// The caller is read by its request's context alone, not by a failed write
// to it: the tunnel's two sides are copied on their own goroutines, so a
// failure on the caller's side cannot be ordered against this one, and a
// break on both sides is taken as the edge's. That can count a cut the
// caller made, and a failure on the caller's side never hides one the edge
// made.
func (p *passTrace) markTunnelBroke(ctx context.Context) {
	p.readCaller(ctx, func() { p.tunnelBroke = true }, true, false)
}

// markAnswerDropped records that the proxy dropped Python's answer and
// answered the caller itself (a 101 it could not switch to, or a failed
// hijack or 101 write), and the caller's state then. A call that failed
// before Python answered has status none, which is never aborted.
func (p *passTrace) markAnswerDropped(ctx context.Context) {
	p.knowCallerAnd(ctx, func() { p.answerDropped = true })
}

// callerDoneLoad is the caller's state as an outcome took it.
func (p *passTrace) callerDoneLoad() bool {
	p.callerMu.Lock()
	defer p.callerMu.Unlock()
	return p.callerDone
}

func (p *passTrace) hasStatus() bool {
	p.mu.Lock()
	ok := p.status > 0
	p.mu.Unlock()
	return ok
}

// sampleCallerDone records whether the caller has gone, keeping the first
// reading once the pass's outcome is known.
func (p *passTrace) sampleCallerDone(ctx context.Context) {
	p.knowCaller(ctx)
}

func (p *passTrace) at(set func(now time.Time)) {
	now := p.now()
	p.mu.Lock()
	set(now)
	p.mu.Unlock()
}

// hooks are the pass's httptrace hooks. Each records the first instant of
// its kind and the last end, so a lookup or dial raced over several
// addresses spans them all. Got1xxResponse marks the first interim response
// header before ReverseProxy forwards it to the caller so blocked 1xx
// forwarding lands in response and added rather than python; the connection
// stays bound until final headers return from RoundTrip (tracedTransport) so
// request writes that finish during a 1xx still land in write.
func (p *passTrace) hooks() *httptrace.ClientTrace {
	// The request's Done is taken now, so a hook that reads the caller never
	// waits on the pass's lock to find it.
	p.mu.Lock()
	reqDone := p.reqDone
	p.mu.Unlock()
	return &httptrace.ClientTrace{
		GetConn: func(string) {
			var prev *writeTimedConn
			p.mu.Lock()
			// Reset state belonging to an earlier attempt when the transport
			// acquires a connection again on a retry, keeping earlier phases.
			prev = p.conn
			p.conn = nil
			p.gotConn = time.Time{}
			p.reused, p.wasIdle, p.idle = false, false, 0
			p.wrote, p.lastWrite, p.activeWrites = time.Time{}, time.Time{}, 0
			p.interimFrom, p.interims = time.Time{}, nil
			p.priorWriteErrors, p.writeFailed = p.writeErrors, false
			p.connWriteFailRead, p.connWriteFailGone = false, false
			p.attempt++
			p.mu.Unlock()
			if prev != nil {
				prev.unbind(p)
			}
		},
		GotConn: func(info httptrace.GotConnInfo) {
			wc := unwrapWriteTimedConn(info.Conn)
			var prev *writeTimedConn
			var attempt uint64
			p.at(func(now time.Time) {
				prev = p.conn
				p.gotConn, p.reused, p.wasIdle, p.idle = now, info.Reused, info.WasIdle, info.IdleTime
				p.conn = wc
				attempt = p.attempt
			})
			if prev != nil && prev != wc {
				prev.unbind(p)
			}
			if wc != nil {
				wc.bind(p, attempt)
			}
		},
		PutIdleConn: func(error) {
			p.unbindConn()
		},
		DNSStart: func(httptrace.DNSStartInfo) {
			p.at(func(now time.Time) {
				if p.dnsStart.IsZero() {
					p.dnsStart = now
				}
			})
		},
		DNSDone: func(info httptrace.DNSDoneInfo) {
			p.at(func(now time.Time) {
				p.dnsDone = now
				if info.Err != nil {
					p.dnsErrors++
				}
			})
		},
		ConnectStart: func(string, string) {
			p.at(func(now time.Time) {
				if p.connectStart.IsZero() {
					p.connectStart = now
				}
			})
		},
		ConnectDone: func(_, _ string, err error) {
			p.at(func(now time.Time) {
				p.connectDone = now
				if err != nil {
					p.connectErrors++
				}
			})
		},
		TLSHandshakeStart: func() {
			p.at(func(now time.Time) {
				if p.tlsStart.IsZero() {
					p.tlsStart = now
				}
			})
		},
		TLSHandshakeDone: func(_ tls.ConnectionState, err error) {
			p.at(func(now time.Time) {
				p.tlsDone = now
				if err != nil {
					p.tlsErrors++
				}
			})
		},
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err != nil {
				// The request's writer can fail with no failed write on the
				// connection (a broken incoming body): the caller is read
				// then, as at a failed connection write.
				gone := p.callerWriteFailed.Load() || isClosed(reqDone)
				p.at(func(time.Time) {
					// A write that failed has no end: its time stays the write's.
					p.failWriteLocked()
					p.keepWriteFailLocked(gone)
				})
				return
			}
			p.at(func(now time.Time) {
				if !p.gotConn.IsZero() {
					p.wrote = now
				}
			})
		},
		// Runs before the proxy's own hook forwards the interim answer;
		// forward's hook, after it, ends the span.
		Got1xxResponse: func(int, textproto.MIMEHeader) error {
			p.at(func(now time.Time) {
				if len(p.interims) < maxInterims {
					p.interimFrom = now
				}
			})
			return nil
		},
	}
}

type interval struct{ from, to time.Time }

// maxInterims bounds the interim spans a pass keeps (see interims).
const maxInterims = 16

// endInterim ends the forward of an interim answer to the caller.
func (p *passTrace) endInterim() {
	p.at(func(now time.Time) {
		if !p.interimFrom.IsZero() {
			p.interims = append(p.interims, interval{p.interimFrom, now})
			p.interimFrom = time.Time{}
		}
	})
}

// interimWithin is how much of [from, to] the proxy spent forwarding interim
// answers, a forward still in progress running to to.
func (p *passTrace) interimWithin(from, to time.Time) time.Duration {
	spans := p.interims
	if !p.interimFrom.IsZero() {
		spans = append(slices.Clip(spans), interval{p.interimFrom, to})
	}
	var in time.Duration
	for _, sp := range spans {
		a, b := sp.from, sp.to
		if a.Before(from) {
			a = from
		}
		if b.After(to) {
			b = to
		}
		if b.After(a) {
			in += b.Sub(a)
		}
	}
	return in
}

// passPhases is a pass's time, by phase and in all, with what its
// connection was.
type passPhases struct {
	total                               time.Duration
	edge, conn, write, python, response time.Duration
	body                                time.Duration
	dns, connect, tls, idle             time.Duration
	connection                          string
	status                              int
	callerDone                          bool
	callerWriteFailed, tunnelBroke      bool
	answerDropped                       bool
	dnsErrors, connectErrors            int
	tlsErrors, writeErrors              int
	slowest                             string
}

// phases reads a pass's phases as of done, its answer written back or its
// copy aborted.
func (p *passTrace) phases(done time.Time) passPhases {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.phasesLocked(done)
}

func (p *passTrace) phasesLocked(done time.Time) passPhases {
	total := span(p.arrived, done)
	body := p.body + span(p.readingSince, done)
	if body > total {
		body = total
	}
	s := passPhases{total: total, body: body, dns: span(p.dnsStart, p.dnsDone),
		connect: span(p.connectStart, p.connectDone), tls: span(p.tlsStart, p.tlsDone), status: p.status,
		callerDone: p.callerDoneLoad(), callerWriteFailed: p.callerWriteFailed.Load(), tunnelBroke: p.tunnelBroke, answerDropped: p.answerDropped,
		dnsErrors: p.dnsErrors, connectErrors: p.connectErrors, tlsErrors: p.tlsErrors, writeErrors: p.writeErrors}
	switch {
	case p.gotConn.IsZero():
		s.connection = PassConnNone
	case p.wasIdle:
		s.connection, s.idle = PassConnIdle, p.idle
	case p.reused:
		s.connection = PassConnHanded
	default:
		s.connection = PassConnNew
	}
	// The python phase starts at the later of WroteRequest and the return of
	// the last Write on the connection before Python's final response headers.
	// If a write started before then has not returned yet, the write did not
	// end before the final headers (or done if no response).
	wrote := p.wrote
	if p.writeFailed {
		// A request that failed to be written was never written: the time
		// after its failure is the write's, not Python's.
		wrote = time.Time{}
	}
	if !wrote.IsZero() {
		lastWrite := p.lastWrite
		if p.activeWrites > 0 {
			bound := done
			if !p.headers.IsZero() {
				bound = p.headers
			}
			if bound.After(lastWrite) {
				lastWrite = bound
			}
		}
		if lastWrite.After(wrote) {
			wrote = lastWrite
		}
	}
	// The transport hands the final headers back while its write goroutine
	// may not yet have run the WroteRequest hook, so the write's end can be
	// marked after the headers, or not at all by the pass's end. A request
	// answered with final headers and no failed write was written by them.
	if !p.headers.IsZero() && p.writeErrors == p.priorWriteErrors && (wrote.IsZero() || p.headers.Before(wrote)) {
		wrote = p.headers
	}
	// The python phase ends at Python's final response headers, never before
	// the write's end.
	pythonEnd := p.headers
	if !pythonEnd.IsZero() && !wrote.IsZero() && pythonEnd.Before(wrote) {
		pythonEnd = wrote
	}
	from := p.arrived
	for _, phase := range []struct {
		to   time.Time
		took *time.Duration
	}{{p.forwarded, &s.edge}, {p.gotConn, &s.conn}, {wrote, &s.write}, {pythonEnd, &s.python}, {done, &s.response}} {
		if phase.to.IsZero() || phase.to.Before(from) {
			// Its end never came: the rest is this phase's.
			*phase.took = span(from, done)
			break
		}
		*phase.took, from = phase.to.Sub(from), phase.to
	}
	// Forwarding Python's interim answers to the caller is the response's
	// time, not Python's, so a caller slow to take a 1xx is not Python's.
	if s.python > 0 {
		to := pythonEnd
		if to.IsZero() {
			to = done
		}
		f := min(p.interimWithin(wrote, to), s.python)
		s.python -= f
		s.response += f
	}
	s.slowest = PassPhaseEdge
	longest := s.edge
	for _, phase := range []struct {
		name string
		took time.Duration
	}{{PassPhaseConn, s.conn}, {PassPhaseWrite, s.write}, {PassPhasePython, s.python}, {PassPhaseResponse, s.response}} {
		if phase.took > longest {
			s.slowest, longest = phase.name, phase.took
		}
	}
	return s
}

// span is to minus from, or 0 when either is unknown or to came first.
func span(from, to time.Time) time.Duration {
	if from.IsZero() || to.IsZero() || to.Before(from) {
		return 0
	}
	return to.Sub(from)
}

// waitBucket is the conn phase, as the counts name it, of a pass that found
// no idle connection (new or handed): a lost SYN is resent after a second,
// and again two seconds later.
func waitBucket(took time.Duration) string {
	switch {
	case took <= 10*time.Millisecond:
		return "le_10ms"
	case took <= 100*time.Millisecond:
		return "le_100ms"
	case took <= time.Second:
		return "le_1s"
	case took <= 2*time.Second:
		return "le_2s"
	}
	return "gt_2s"
}

// addedBuckets lists the buckets of a pass's added time (total less python
// less caller body read time) in the order countsLine and totalsJSON write
// them.
var addedBuckets = []string{
	"le_5ms", "le_10ms", "le_25ms", "le_50ms", "le_100ms", "le_250ms", "le_1s", "gt_1s",
}

// addedBucket is the time a pass spent outside Python and caller body reads
// (total less python less body), as the counts name it.
func addedBucket(took time.Duration) string {
	switch {
	case took <= 5*time.Millisecond:
		return "le_5ms"
	case took <= 10*time.Millisecond:
		return "le_10ms"
	case took <= 25*time.Millisecond:
		return "le_25ms"
	case took <= 50*time.Millisecond:
		return "le_50ms"
	case took <= 100*time.Millisecond:
		return "le_100ms"
	case took <= 250*time.Millisecond:
		return "le_250ms"
	case took <= time.Second:
		return "le_1s"
	}
	return "gt_1s"
}

// passTimer keeps the passes' counts and writes their lines.
type passTimer struct {
	prefix      string
	totalPrefix string
	process     string
	startedMS   int64
	match       func(*http.Request) bool
	logf        func(string, ...any)
	clock       func() time.Time
	every       time.Duration
	// slow and lines are SlowPass (or SlowSettlePass, or SlowHeartbeatPass)
	// and SlowPassLines; a test shortens them.
	slow  time.Duration
	lines int

	// Lock order for passTimer and passTrace: flushMu (passes, then
	// settlePasses, then heartbeatPasses) before mu, and mu before pass.mu. No
	// path acquires an earlier lock while holding a later one. startLine holds
	// the all-zero start snapshot captured at creation so no later snapshot of
	// this timer can precede it.
	flushMu      sync.Mutex
	startLine    string
	startWritten bool
	flushedLast  bool

	mu      sync.Mutex
	started time.Time // the first pass of the un-emitted tally in period, on clock
	window  time.Time // the current period's start, on clock
	logged  int       // the current period's slow-pass lines
	total   passTally
	period  passTally
	// out is the writer's queue: its goroutine starts with the first line
	// and ends once FlushPasses has closed the queue (closed).
	out           chan string
	writing       bool
	closed        bool
	writerStopped chan struct{}
}

// passTally is the passes' counts: the passes, of which aborted (the
// proxy's copy broke off) and cut (aborted or ended with no status from
// Python while the caller had not gone when the outcome was first known), by their
// connection, the conn phase of those that found no idle connection (wait,
// by waitBucket), the time added outside Python and caller body reads
// (added, by addedBucket), Python's answer status ("none" when no answer
// came), the slow passes, by their slowest phase, those not logged past the
// bound, and the lines the writer's queue could not take.
type passTally struct {
	passes, aborted, cut, slow, unlogged, dropped int64
	connection, wait, slowBy, added, status       map[string]int64
}

func newPassTally() passTally {
	return passTally{
		connection: map[string]int64{},
		wait:       map[string]int64{},
		slowBy:     map[string]int64{},
		added:      map[string]int64{},
		status:     map[string]int64{},
	}
}

func newPassTimer(logf func(string, ...any), clock func() time.Time, process string, startedMS int64, every time.Duration) *passTimer {
	return newTimer("fastpath edge pass", passTotalPrefix, SlowPass, func(r *http.Request) bool {
		return r.Method == http.MethodPost && authorizeRoutes[r.URL.Path]
	}, logf, clock, process, startedMS, every)
}

func newSettlePassTimer(logf func(string, ...any), clock func() time.Time, process string, startedMS int64, every time.Duration) *passTimer {
	return newTimer("fastpath edge settle pass", settlePassTotalPrefix, SlowSettlePass, func(r *http.Request) bool {
		return r.Method == http.MethodPost && r.URL.Path == settlePath
	}, logf, clock, process, startedMS, every)
}

func newHeartbeatPassTimer(logf func(string, ...any), clock func() time.Time, process string, startedMS int64, every time.Duration) *passTimer {
	return newTimer("fastpath edge heartbeat pass", heartbeatPassTotalPrefix, SlowHeartbeatPass, func(r *http.Request) bool {
		return r.Method == http.MethodPost && r.URL.Path == heartbeatPath
	}, logf, clock, process, startedMS, every)
}

func newTimer(prefix, totalPrefix string, slow time.Duration, match func(*http.Request) bool,
	logf func(string, ...any), clock func() time.Time, process string, startedMS int64, every time.Duration) *passTimer {
	if every <= 0 {
		every = time.Minute
	}
	if clock == nil {
		clock = time.Now
	}
	pt := &passTimer{
		prefix:        prefix,
		totalPrefix:   totalPrefix,
		process:       process,
		startedMS:     startedMS,
		match:         match,
		logf:          logf,
		clock:         clock,
		every:         every,
		slow:          slow,
		lines:         SlowPassLines,
		total:         newPassTally(),
		period:        newPassTally(),
		out:           make(chan string, passQueue),
		writerStopped: make(chan struct{}),
	}
	pt.startLine = pt.formatTotals(0, startedMS, pt.total)
	return pt
}

func (pt *passTimer) now() time.Time {
	if pt != nil && pt.clock != nil {
		return pt.clock()
	}
	return time.Now()
}

// start is a trace for a request this timer times, nil for any other. It
// wraps a non-empty incoming body so reads waiting on the caller are summed
// on the trace.
func (pt *passTimer) start(r *http.Request) *passTrace {
	if pt == nil || !pt.match(r) {
		return nil
	}
	p := &passTrace{timer: pt, arrived: pt.now()}
	if r.Body != nil && r.Body != http.NoBody {
		r.Body = &timedBody{ReadCloser: r.Body, pass: p, ctx: r.Context()}
	}
	return p
}

// finish records whether the caller had gone if no earlier failure already
// recorded it, then takes the pass's end time, phases and counts under one
// hold of pt.mu (acquiring pt.mu before p.mu). Taking done and counting under
// pt.mu from the same clock that snapshotTotalsLocked reads ensures every
// snapshot either counts the pass or has its time at or before the pass's done.
func (pt *passTimer) finish(p *passTrace, ctx context.Context, aborted bool) {
	if pt == nil || p == nil {
		return
	}
	// An outcome from here on did not end the pass: readings begun after this
	// mark nothing, and the caller-failed flag is read before the caller's
	// state is (which reads it again), so a failure the reading missed does
	// not make the pass aborted.
	p.callerMu.Lock()
	p.ending = true
	p.callerMu.Unlock()
	callerWriteFailed := p.callerWriteFailed.Load()
	// Read the caller's state if no earlier failure already recorded it, before
	// the pass's end time is taken, because a cancellation after that did not
	// cause the break and the pass is cut.
	p.readCaller(ctx, nil, false, true)
	// Every reading that can mark an outcome began before the end did, so once
	// they are kept the marks are final.
	p.awaitCallerReadings()
	p.mu.Lock()
	tunnelBroke, answerDropped := p.tunnelBroke, p.answerDropped
	if !p.entered {
		p.mu.Unlock()
		return
	}
	// A request whose write to Python failed and that Python never answered
	// had its outcome when the write failed.
	writeFailed, writeFailGone := p.connWriteFailRead && p.headers.IsZero(), p.connWriteFailGone
	p.mu.Unlock()
	if writeFailed {
		p.callerMu.Lock()
		p.keepReadingLocked(writeFailGone)
		p.callerMu.Unlock()
	}

	pt.mu.Lock()
	defer pt.mu.Unlock()
	p.mu.Lock()
	done := pt.now()
	p.ended = done
	s := p.phasesLocked(done)
	s.callerWriteFailed, s.tunnelBroke, s.answerDropped = callerWriteFailed, tunnelBroke, answerDropped
	p.mu.Unlock()
	pt.observePhasesLocked(done, s, aborted || s.callerWriteFailed || s.tunnelBroke || s.answerDropped)
}

// observe counts a pass that ended at done (aborted when the proxy's copy
// broke off), queues the period's counts line first if the period has
// ended, and the pass's line if it was slow and the period's bound allows.
// If a counts line cannot be queued, the period's tally stays and merges
// into the next period's so every pass reaches some written counts line.
// Reading the pass's phases, counting and queueing share one hold of mu
// (acquiring pt.mu before p.mu), so a pass is never counted without its line
// queued or counted dropped.
func (pt *passTimer) observe(p *passTrace, done time.Time, aborted bool) {
	pt.mu.Lock()
	defer pt.mu.Unlock()
	s := p.phases(done)
	pt.observePhasesLocked(done, s, aborted)
}

func (pt *passTimer) observePhasesLocked(done time.Time, s passPhases, aborted bool) {
	if pt.started.IsZero() {
		pt.started, pt.window = done, done
	} else if done.Sub(pt.window) >= pt.every {
		if pt.period.passes == 0 {
			pt.started, pt.window, pt.logged = done, done, 0
		} else if pt.closed {
			// After FlushPasses no further counts line will be written.
			pt.period, pt.started, pt.window, pt.logged = newPassTally(), done, done, 0
			pt.total.dropped++
			pt.period.dropped++
		} else if pt.tryQueueLocked(pt.countsLine(pt.period, span(pt.started, done))) {
			pt.period, pt.started, pt.window, pt.logged = newPassTally(), done, done, 0
		} else {
			// Keep period and started so the counts merge into the next period
			// with seconds spanning both.
			pt.window, pt.logged = done, 0
		}
	}
	slow := s.total > pt.slow
	line := slow && pt.logged < pt.lines
	if line {
		pt.logged++
	}
	added := addedBucket(max(0, s.total-s.python-s.body))
	status := "none"
	if s.status > 0 {
		status = strconv.Itoa(s.status)
	}
	// A pass without a received response status is never aborted: no response
	// copy began, including when the transport panicked before headers.
	aborted = aborted && s.status > 0
	cut := !s.callerDone && (aborted || s.status == 0)
	for _, t := range []*passTally{&pt.total, &pt.period} {
		t.passes++
		t.connection[s.connection]++
		if s.connection == PassConnNew || s.connection == PassConnHanded {
			t.wait[waitBucket(s.conn)]++
		}
		t.added[added]++
		t.status[status]++
		if aborted {
			t.aborted++
		}
		if cut {
			t.cut++
		}
		if slow {
			t.slow++
			t.slowBy[s.slowest]++
			if !line {
				t.unlogged++
			}
		}
	}
	if line {
		slowLine := fmt.Sprintf("%s slow: status=%s aborted=%t cut=%t total_ms=%d phase=%s edge_ms=%d "+
			"conn_ms=%d write_ms=%d python_ms=%d response_ms=%d body_ms=%d connection=%s idle_ms=%d dns_ms=%d "+
			"connect_ms=%d tls_ms=%d dns_errors=%d connect_errors=%d tls_errors=%d write_errors=%d", pt.prefix,
			statusName(s.status), aborted, cut, s.total.Milliseconds(), s.slowest, s.edge.Milliseconds(),
			s.conn.Milliseconds(), s.write.Milliseconds(), s.python.Milliseconds(), s.response.Milliseconds(),
			s.body.Milliseconds(), s.connection, s.idle.Milliseconds(), s.dns.Milliseconds(),
			s.connect.Milliseconds(), s.tls.Milliseconds(), s.dnsErrors, s.connectErrors, s.tlsErrors,
			s.writeErrors)
		if !pt.tryQueueLocked(slowLine) {
			pt.total.dropped++
			pt.period.dropped++
		}
	}
}

// flushTotals writes the timer's running totals whole, preceded by its
// all-zero start line if not yet written. The time and totals are taken under
// the lock that a count takes so the line holds exactly what was counted by
// its time. After last=1 is written, no further totals line is written.
func (pt *passTimer) flushTotals(last bool) {
	if pt == nil {
		return
	}
	pt.flushMu.Lock()
	defer pt.flushMu.Unlock()
	start := pt.takeStartLocked()
	line := pt.snapshotTotalsLocked(last)
	if start != "" {
		pt.logf("%s", start)
	}
	if line != "" {
		pt.logf("%s", line)
	}
}

// takeStartLocked returns the timer's captured all-zero start line once while
// holding flushMu, returning "" once it has been taken or after last=1.
func (pt *passTimer) takeStartLocked() string {
	if pt.startWritten || pt.flushedLast {
		return ""
	}
	pt.startWritten = true
	return pt.startLine
}

// snapshotTotalsLocked formats the timer's running totals line while holding
// flushMu, returning "" if last=1 has already been snapshotted.
func (pt *passTimer) snapshotTotalsLocked(last bool) string {
	if pt.flushedLast {
		return ""
	}
	pt.mu.Lock()
	at := pt.now().UnixMilli()
	ended := 0
	if last {
		ended = 1
	}
	line := pt.formatTotals(ended, at, pt.total)
	pt.mu.Unlock()
	if last {
		pt.flushedLast = true
	}
	return line
}

func (pt *passTimer) formatTotals(ended int, at int64, t passTally) string {
	var b strings.Builder
	fmt.Fprintf(&b, `{"passes":%d,"aborted":%d,"cut":%d,"added":{`, t.passes, t.aborted, t.cut)
	for i, k := range addedBuckets {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, "%q:%d", k, t.added[k])
	}
	status := t.status
	if status == nil {
		status = map[string]int64{}
	}
	fmt.Fprintf(&b, `},"status":%s}`, jsonOf(status))
	return fmt.Sprintf("%sprocess=%s started_ms=%d last=%d at_ms=%d totals=%s",
		pt.totalPrefix, pt.process, pt.startedMS, ended, at, b.String())
}

// countsLine is a period's counts, over took (its first pass to the pass
// that ended it).
func (pt *passTimer) countsLine(t passTally, took time.Duration) string {
	var added strings.Builder
	added.WriteByte('{')
	for _, k := range addedBuckets {
		if n := t.added[k]; n > 0 {
			if added.Len() > 1 {
				added.WriteByte(',')
			}
			fmt.Fprintf(&added, "%q:%d", k, n)
		}
	}
	added.WriteByte('}')
	return fmt.Sprintf("%s: seconds=%d passes=%d aborted=%d connection=%s conn_wait=%s slow=%d "+
		"slow_by_phase=%s unlogged=%d dropped=%d added=%s", pt.prefix, int64(took.Seconds()), t.passes, t.aborted,
		jsonOf(t.connection), jsonOf(t.wait), t.slow, jsonOf(t.slowBy), t.unlogged, t.dropped, added.String())
}

// tryQueueLocked hands a line to the writer, starting it with the first, and
// reports whether the queue took it. mu is held.
func (pt *passTimer) tryQueueLocked(line string) bool {
	if pt.closed {
		return false
	}
	if !pt.writing {
		pt.writing = true
		go pt.write()
	}
	select {
	case pt.out <- line:
		return true
	default:
		return false
	}
}

// write logs the queued lines until the queue is closed.
func (pt *passTimer) write() {
	defer close(pt.writerStopped)
	for line := range pt.out {
		pt.logf("%s", line)
	}
}

func (pt *passTimer) closeQueue() (counts string, ok bool) {
	if pt == nil {
		return "", false
	}
	pt.mu.Lock()
	if pt.closed {
		pt.mu.Unlock()
		return "", false
	}
	pt.closed = true
	if pt.period.passes > 0 {
		counts = pt.countsLine(pt.period, span(pt.started, pt.now()))
		pt.period = newPassTally()
	}
	writing := pt.writing
	pt.mu.Unlock()
	// No line is queued once closed is set: tryQueueLocked checks it under mu.
	close(pt.out)
	if writing {
		<-pt.writerStopped
	}
	return counts, true
}

func (pt *passTimer) flush() {
	counts, ok := pt.closeQueue()
	if !ok {
		return
	}
	pt.flushMu.Lock()
	defer pt.flushMu.Unlock()
	start := pt.takeStartLocked()
	line := pt.snapshotTotalsLocked(true)
	if counts != "" {
		pt.logf("%s", counts)
	}
	if start != "" {
		pt.logf("%s", start)
	}
	if line != "" {
		pt.logf("%s", line)
	}
}

// PassTotalsStarted returns a channel closed once each pass timer's all-zero
// start line has been written. A caller that serves the edge waits on it
// before accepting requests so no pass completes before its timer's start line
// is emitted.
func (e *Edge) PassTotalsStarted() <-chan struct{} {
	if e.passTotalsStarted == nil {
		ch := make(chan struct{})
		close(ch)
		return ch
	}
	return e.passTotalsStarted
}

func (e *Edge) markPassTotalsStarted() {
	if e.passTotalsStarted != nil {
		e.passTotalsStartedOnce.Do(func() { close(e.passTotalsStarted) })
	}
}

// flushStartPassTotals writes each pass timer's captured all-zero start line
// once, holding each timer's flushMu across its write so no later snapshot of
// that timer can precede its start line.
func (e *Edge) flushStartPassTotals() {
	timers := [3]*passTimer{e.passes, e.settlePasses, e.heartbeatPasses}
	var starts [3]string
	var locked [3]bool
	defer func() {
		for i := len(timers) - 1; i >= 0; i-- {
			if locked[i] {
				timers[i].flushMu.Unlock()
			}
		}
	}()
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		pt.flushMu.Lock()
		locked[i] = true
	}
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		starts[i] = pt.takeStartLocked()
	}
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		if starts[i] != "" {
			pt.logf("%s", starts[i])
		}
		locked[i] = false
		pt.flushMu.Unlock()
	}
}

// flushPassTotals captures every pass timer's totals snapshot before writing
// any line, so a blocked write on one timer never delays another timer's
// snapshot across a time boundary. Any unwritten start line is written before
// its timer's later snapshot.
func (e *Edge) flushPassTotals(last bool, counts [3]string) {
	timers := [3]*passTimer{e.passes, e.settlePasses, e.heartbeatPasses}
	var starts [3]string
	var lines [3]string
	var locked [3]bool
	defer func() {
		for i := len(timers) - 1; i >= 0; i-- {
			if locked[i] {
				timers[i].flushMu.Unlock()
			}
		}
	}()
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		pt.flushMu.Lock()
		locked[i] = true
	}
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		starts[i] = pt.takeStartLocked()
		lines[i] = pt.snapshotTotalsLocked(last)
	}
	for i, pt := range timers {
		if pt == nil {
			continue
		}
		if counts[i] != "" {
			pt.logf("%s", counts[i])
		}
		if starts[i] != "" {
			pt.logf("%s", starts[i])
		}
		if lines[i] != "" {
			pt.logf("%s", lines[i])
		}
		locked[i] = false
		pt.flushMu.Unlock()
	}
}

// runPassTotals starts the periodic ticker, writes each pass timer's captured
// all-zero start line even if ctx is already cancelled, signals
// PassTotalsStarted, and then writes running totals every minute whether or
// not any pass came until ctx ends. FlushPasses writes the last=1 lines at
// shutdown.
func (e *Edge) runPassTotals(ctx context.Context) {
	every := e.cfg.ShadowEvery
	if every <= 0 && e.passes != nil {
		every = e.passes.every
	}
	if every <= 0 {
		every = time.Minute
	}
	// Start the ticker before writing the initial batch so a blocked startup
	// write does not push the first periodic snapshot back by another minute.
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	e.flushStartPassTotals()
	e.markPassTotalsStarted()
	if ctx.Err() != nil {
		return
	}
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if ctx.Err() != nil {
				return
			}
			e.flushPassTotals(false, [3]string{})
		}
	}
}

// FlushPasses ends the passes' timing at shutdown, once the edge's handlers
// and Run have returned: the lines still queued are written, then the last
// period's counts and each timer's last=1 totals line (preceded by its
// all-zero start line if unwritten), and any queued reverse proxy error lines
// are drained. A pass after it is counted, its lines dropped, and no further
// totals line is written.
func (e *Edge) FlushPasses() {
	timers := [3]*passTimer{e.passes, e.settlePasses, e.heartbeatPasses}
	var counts [3]string
	anyOpen := false
	for i, pt := range timers {
		if c, ok := pt.closeQueue(); ok {
			counts[i] = c
			anyOpen = true
		}
	}
	if anyOpen {
		e.flushPassTotals(true, counts)
		e.markPassTotalsStarted()
	}
	e.proxyErrors.flush()
}

// proxyErrorLog is the reverse proxy's ErrorLog writer. It hands each line to
// one writer goroutine through a bounded queue so no request waits on a log
// write or shares the standard logger's mutex with a blocked timing writer.
// Lines that do not fit are dropped and counted in a line of their own when
// the queue drains or at FlushPasses.
type proxyErrorLog struct {
	logf func(string, ...any)
	cap  int

	mu      sync.Mutex
	queue   []string
	dropped int64
	writing bool
	closed  bool
	stopped chan struct{}
}

func newProxyErrorLog(logf func(string, ...any), limit int) *proxyErrorLog {
	return &proxyErrorLog{logf: logf, cap: limit}
}

func (l *proxyErrorLog) Write(p []byte) (int, error) {
	line := string(bytes.TrimSuffix(p, []byte("\n")))
	l.mu.Lock()
	if l.closed || len(l.queue) >= l.cap {
		l.dropped++
		l.mu.Unlock()
		return len(p), nil
	}
	l.queue = append(l.queue, line)
	if !l.writing {
		l.writing = true
		l.stopped = make(chan struct{})
		go l.write(l.stopped)
	}
	l.mu.Unlock()
	return len(p), nil
}

func (l *proxyErrorLog) write(stopped chan struct{}) {
	defer close(stopped)
	for {
		l.mu.Lock()
		if len(l.queue) > 0 {
			line := l.queue[0]
			l.queue[0] = ""
			l.queue = l.queue[1:]
			if len(l.queue) == 0 {
				l.queue = nil
			}
			l.mu.Unlock()
			l.logf("%s", line)
			continue
		}
		if l.dropped > 0 {
			dropped := l.dropped
			l.dropped = 0
			l.mu.Unlock()
			l.logf("%s%d", proxyErrorDroppedPrefix, dropped)
			continue
		}
		l.writing = false
		l.mu.Unlock()
		return
	}
}

func (l *proxyErrorLog) flush() {
	if l == nil {
		return
	}
	l.mu.Lock()
	if l.closed {
		l.mu.Unlock()
		return
	}
	l.closed = true
	var stopped chan struct{}
	if l.writing {
		stopped = l.stopped
	}
	l.mu.Unlock()
	if stopped != nil {
		<-stopped
	}
	l.mu.Lock()
	dropped := l.dropped
	l.dropped = 0
	l.mu.Unlock()
	if dropped > 0 {
		l.logf("%s%d", proxyErrorDroppedPrefix, dropped)
	}
}

// statusName is Python's status as the line names it: unreached when no
// answer came.
func statusName(status int) string {
	if status == 0 {
		return "unreached"
	}
	return strconv.Itoa(status)
}

// PassCounts are the timed passes' counts since the edge started (see
// passTally).
type PassCounts struct {
	Passes, Aborted, Cut, Slow, Unlogged, Dropped int64
	Connection, Wait, SlowBy, Added, Status       map[string]int64
}

func (pt *passTimer) counts() PassCounts {
	if pt == nil {
		return PassCounts{}
	}
	pt.mu.Lock()
	defer pt.mu.Unlock()
	t := pt.total
	return PassCounts{
		Passes: t.passes, Aborted: t.aborted, Cut: t.cut, Slow: t.slow, Unlogged: t.unlogged, Dropped: t.dropped,
		Connection: maps.Clone(t.connection), Wait: maps.Clone(t.wait), SlowBy: maps.Clone(t.slowBy),
		Added: maps.Clone(t.added), Status: maps.Clone(t.status),
	}
}

// PassCounts are the authorize counts now.
func (e *Edge) PassCounts() PassCounts {
	return e.passes.counts()
}

// SettlePassCounts are the settle counts now.
func (e *Edge) SettlePassCounts() PassCounts {
	return e.settlePasses.counts()
}

// HeartbeatPassCounts are the heartbeat counts now.
func (e *Edge) HeartbeatPassCounts() PassCounts {
	return e.heartbeatPasses.counts()
}

// tracedTransport attaches a pass's hooks to the request the proxy sends,
// and marks the final headers and Python's status; a request with no pass
// in its context unbinds any previous pass when it takes an idle connection.
type tracedTransport struct{ base http.RoundTripper }

// websocketKey marks a WebSocket upgrade, which Go's own TLS dial offers no
// protocols for, so NewTransport's dial offers none either.
type websocketKey struct{}

// upgradeAccepted is whether Go's proxy switches to Python's 101 with these
// headers: the protocol Python names is the one asked for (httputil's
// handleUpgradeResponse). The proxy refuses an unprintable protocol asked
// for before forwarding, so one equal to it is printable, as the proxy also
// requires.
func upgradeAccepted(req, resp http.Header) bool {
	return asciiEqualFold(upgradeType(req), upgradeType(resp))
}

// upgradeType is httputil's.
func upgradeType(h http.Header) string {
	if !httpguts.HeaderValuesContainsToken(h["Connection"], "Upgrade") {
		return ""
	}
	return h.Get("Upgrade")
}

// websocketUpgrade is net/http's requiresHTTP1, with its token rule.
func websocketUpgrade(r *http.Request) bool {
	return hasToken(r.Header.Get("Connection"), "upgrade") && asciiEqualFold(r.Header.Get("Upgrade"), "websocket")
}

// hasToken is net/http's.
func hasToken(v, token string) bool {
	if len(token) > len(v) || token == "" {
		return false
	}
	if v == token {
		return true
	}
	boundary := func(b byte) bool { return b == ' ' || b == ',' || b == '\t' }
	for sp := 0; sp <= len(v)-len(token); sp++ {
		if b := v[sp]; b != token[0] && b|0x20 != token[0] {
			continue
		}
		if sp > 0 && !boundary(v[sp-1]) {
			continue
		}
		if end := sp + len(token); end != len(v) && !boundary(v[end]) {
			continue
		}
		if asciiEqualFold(v[sp:sp+len(token)], token) {
			return true
		}
	}
	return false
}

func (t tracedTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if websocketUpgrade(r) {
		r = r.WithContext(context.WithValue(r.Context(), websocketKey{}, true))
	}
	p, ok := r.Context().Value(passKey{}).(*passTrace)
	if !ok {
		return t.base.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), &httptrace.ClientTrace{
			GotConn: func(info httptrace.GotConnInfo) {
				if wc := unwrapWriteTimedConn(info.Conn); wc != nil {
					wc.bind(nil, 0)
				}
			},
		})))
	}
	done := r.Context().Done()
	p.mu.Lock()
	p.entered = true
	p.reqDone = done
	p.mu.Unlock()
	defer p.unbindConn()
	out := r.WithContext(httptrace.WithClientTrace(r.Context(), p.hooks()))
	resp, err := t.base.RoundTrip(out)
	if err != nil {
		p.sampleCallerDone(r.Context())
		return nil, err
	}
	// A status Go's server cannot write (outside 100 to 999) makes the
	// proxy's forward panic, so Python's answer never reaches the caller: the
	// pass counts it as none, its outcome known now. So does a 101 the proxy
	// will not switch to, which it drops for an answer of its own. The
	// caller's state is taken first, before the answer's time and the pass's
	// lock, so no later cancellation can change it.
	writable := resp.StatusCode >= 100 && resp.StatusCode <= 999
	if !writable {
		p.knowCaller(r.Context())
	} else {
		p.knowUpgradeRejected(r, resp)
	}
	p.at(func(now time.Time) {
		p.headers = now
		if writable {
			p.status = resp.StatusCode
		}
	})
	if resp.StatusCode == http.StatusSwitchingProtocols {
		if rwc, ok := resp.Body.(io.ReadWriteCloser); ok {
			ctx := r.Context()
			resp.Body = wrapTunnelBody(rwc, func() { p.markTunnelBroke(ctx) })
		}
	} else if resp.Body != nil && resp.Body != http.NoBody {
		resp.Body = &passResponseBody{ReadCloser: resp.Body, pass: p, ctx: r.Context()}
	}
	return resp, nil
}

// forward passes a request to Python, timing it when pass is not nil. A
// copy that breaks off makes the proxy panic with http.ErrAbortHandler,
// which the server handles; the pass is counted, aborted, on the way. A
// failed write or flush to the caller also counts the pass aborted even if
// the proxy discards the flush error. A request the proxy refuses before
// entering the traced transport's RoundTrip is not counted.
func (e *Edge) forward(w http.ResponseWriter, r *http.Request, pass *passTrace) {
	if pass == nil {
		e.proxy.ServeHTTP(w, r)
		return
	}
	pw := &passResponseWriter{ResponseWriter: w, pass: pass, ctx: r.Context()}
	pt := pass.timer
	if pt == nil {
		pt = e.passes
	}
	pass.at(func(now time.Time) { pass.forwarded = now })
	inCtx := r.Context()
	completed := false
	defer func() {
		pt.finish(pass, inCtx, !completed)
	}()
	// Attached before the proxy's own trace, so it runs after the proxy's
	// hook has forwarded an interim answer to the caller.
	ctx := httptrace.WithClientTrace(context.WithValue(inCtx, passKey{}, pass), &httptrace.ClientTrace{
		Got1xxResponse: func(int, textproto.MIMEHeader) error {
			pass.endInterim()
			return nil
		},
	})
	e.proxy.ServeHTTP(pw, r.WithContext(ctx))
	completed = true
}
