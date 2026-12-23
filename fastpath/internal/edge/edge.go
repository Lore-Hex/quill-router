// Package edge is the fast path's front for the enclave's control-plane
// calls (docs/design/fast-admission-enclave-direct.md, E1): it stands behind
// the one host the enclave reaches, checks the internal token and the boot
// signature the enclave puts on each request, and passes the request to
// Python unchanged with its verdict in a header, returning Python's answer
// unchanged. Python decides everything; the verdict is compared with
// Python's own check of the same signature, so the edge's check is proven
// on real traffic before anything is decided here.
//
// The verdict is the signature alone: the header well formed, a registered
// and verified boot under its key id, and that boot's key over the method,
// the path and the exact body. Python's further questions, whether the
// body names the key the signature is bound to and whether the boot's
// image digest is accepted, are Python's until the edge decides (E2).
//
// With a routing snapshot configured (SnapshotConfig, E2), the edge also
// polls Python's signed routing snapshot and keeps the last good copy, and
// with the shadow on it evaluates each authorize it passes on against that
// copy, off the request path, and counts how Go's answer compares with
// Python's (shadow.go). Python still decides, and its answer still reaches
// the enclave byte for byte.
//
// With an edge policy configured (PolicyConfig, E2 G8), the edge also polls
// Python's signed edge policy, the live settings it would gate on, and
// keeps the newest copy until its not_after (policy.go).
//
// With the decide shadow on (DecideShadowConfig, E2 G10), the edge runs its
// decide pipeline (decide.go) over each authorize it passes on, off the
// request path, and compares what it would have answered with Python's
// answer and, sampled, Python's rows (shadow_full.go). Python still
// decides, and its answer still reaches the enclave byte for byte.
//
// With the decide path on (DecideConfig, E2 G11, -edge-decide), the edge
// answers an authorize in the cohort itself: it admits it through the
// node's front door, inserts its two rows and writes the 200, or Python's
// 503 when the insert's outcome is not known; every other request still
// passes to Python unchanged (decide_path.go).
//
// Every authorize, every settle and every heartbeat the edge passes to
// Python with the internal token is timed, each on its own timer, from its
// arrival to its answer written back, in phases that tell the edge's own
// time, the connection to Python, Python's answer and the answer's way back
// apart; a slow pass is logged with its phases, and each period's counts in
// one line (pass_timing.go).
package edge

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/textproto"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/pyb64"
)

const (
	// BootHeader carries the enclave's boot signature: `kid=K,sig=S`, S the
	// base64url of an Ed25519 signature over Digest (gateway_boot.py).
	BootHeader = "X-TR-Boot-Auth"
	// VerdictHeader carries the edge's verdict on BootHeader to Python.
	VerdictHeader = "X-TR-Edge-Boot"
	// TokenHeader carries the internal service token the enclave sends; a
	// bearer token in Authorization is read first, as Python reads it
	// (require_internal_gateway).
	TokenHeader = "X-Trustedrouter-Internal-Token"

	maxBody = 16 << 20
	maxKid  = 128
	maxSig  = 256

	// DefaultBootWait is how long the edge's boot read may take before its
	// verdict is Unread, when Config.BootWait is 0.
	DefaultBootWait = 2 * time.Second
)

var bootAuthDomain = []byte("tr-authorize-v1")

// pythonSpace is what str.strip() strips from a header value Python has
// decoded as Latin-1, one byte a character: ASCII whitespace, the C0
// separators, NEL and the no-break space. Trimmed byte by byte, since the
// value's bytes are not UTF-8 to Python.
var pythonSpace = [256]bool{'\t': true, '\n': true, '\v': true, '\f': true, '\r': true, 0x1c: true, 0x1d: true,
	0x1e: true, 0x1f: true, ' ': true, 0x85: true, 0xa0: true}

func trimPythonSpace(s string) string {
	start, end := 0, len(s)
	for start < end && pythonSpace[s[start]] {
		start++
	}
	for end > start && pythonSpace[s[end-1]] {
		end--
	}
	return s[start:end]
}

// Verdict is what the edge found about a request's boot signature.
type Verdict string

const (
	// Verified: one registered, verified boot signed the request.
	Verified Verdict = "verified"
	// Invalid: the header is malformed or repeated, the boot is unknown or
	// unverified, or the signature does not verify.
	Invalid Verdict = "invalid"
	// Unread: the boot could not be read within BootWait; Python decides as
	// it would alone.
	Unread Verdict = "unread"
	// Absent: the request carries no boot signature.
	Absent Verdict = "absent"
	// Unchecked: the body is larger than the edge reads, or the path has
	// bytes outside printable ASCII, which Python's server decodes by rules
	// the edge does not repeat; passed through.
	Unchecked Verdict = "unchecked"
)

// Boot is a registered enclave boot: its key id, its Ed25519 public key,
// whether its registration was verified, and what the decide pipeline gates
// on besides (decision 8 and §6 of docs/design/fast-admission-e2-decide.md):
// the image digest it attested and whether it declared usage heartbeats.
type Boot struct {
	Kid                    string
	PublicKey              ed25519.PublicKey
	Verified               bool
	ImageDigest            string
	DeclaresUsageHeartbeat bool
}

// Boots reads a boot by its key id: the boot and true, or false for none.
type Boots interface {
	Boot(ctx context.Context, kid string) (Boot, bool, error)
}

// Config is an edge's: the internal token, Python's internal surface, where
// boots come from, how long a boot read is kept (a boot's key never
// changes; a miss is kept a tenth as long), and how long a boot read may
// take before the verdict is Unread and the request goes on.
type Config struct {
	Token    string
	Upstream *url.URL
	Boots    Boots
	BootTTL  time.Duration
	BootWait time.Duration
	// BootAttempt bounds the first try of a boot read inside BootWait, with
	// one retry under the rest of BootWait on a timeout; 0 tries once.
	BootAttempt time.Duration
	// Clock is read from concurrent handlers, during and after a response, so
	// it must be safe for concurrent use; nil is time.Now.
	Clock              func() time.Time
	Transport          http.RoundTripper
	AsyncTicketTimeout time.Duration
	AsyncTicketGrace   time.Duration
	// Serving is the node's state for the balancer's health check; nil
	// means serving.
	Serving func() bool
	// Snapshot is the routing snapshot's poll and the shadow comparator;
	// its URL nil runs neither.
	Snapshot SnapshotConfig
	// Policy is the edge policy's poll (policy.go); its URL nil polls
	// nothing and the policy is always absent.
	Policy PolicyConfig
	// ShadowEvery is how often the comparator logs its counts (a minute
	// when 0); Logf is where the poll and the comparator log (log.Printf
	// when nil). Both log metadata alone.
	ShadowEvery time.Duration
	Logf        func(format string, args ...any)
	// Admitter holds the node's front door once its admission node has
	// made it (admit.go); nil, or unbound, is none, and the decide path
	// passes everything (owner.unreachable).
	Admitter *LateAdmitter
	// DecideShadow, when set, runs the full-response shadow
	// (shadow_full.go, -edge-decide-shadow): the decide pipeline over each
	// authorize the edge passes on, compared with Python's answer and,
	// sampled, its rows. It needs the snapshot and the policy configured.
	// Nil runs none: no cache, no reads, no goroutines.
	DecideShadow *DecideShadowConfig
	// Decide, when set, runs the decide path (decide_path.go,
	// -edge-decide): the edge admits, inserts and answers the authorizes it
	// decides. It needs the snapshot and the policy configured. Nil answers
	// nothing: every request passes to Python.
	Decide *DecideConfig
	// Settles, when set, works out async-v1 settles beside Python and answers
	// those the policy names (settle.go). Nil passes every settle unchanged.
	Settles *SettleConfig
	// Heartbeats, when set, checks and prices heartbeats beside Python and
	// compares its pre-owner verdict with Python's answer (heartbeat.go). Nil
	// passes every heartbeat unchanged.
	Heartbeats *HeartbeatConfig
}

// Edge serves the enclave's control-plane paths.
type Edge struct {
	cfg     Config
	process string
	proxy   *httputil.ReverseProxy
	mu      sync.Mutex
	boots   map[string]cachedBoot
	// poller and shadow are nil unless the snapshot is configured, and the
	// shadow unless it is on.
	poller *poller
	shadow *shadow
	// policy is nil unless the edge policy is configured.
	policy *policyPoller
	// full is nil unless the decide shadow is on, and decider unless the
	// decide path is.
	full       *fullShadow
	decider    *decider
	settles    *settles
	heartbeats *heartbeats
	tickets    *ticketClient
	// passes times the authorizes, settlePasses times the settles and
	// heartbeatPasses times the heartbeats passed to Python (pass_timing.go).
	// passTotalsStarted closes once each timer's all-zero start line has been
	// written. proxyErrors buffers the reverse proxy's ErrorLog writes off the
	// request path.
	passes                *passTimer
	settlePasses          *passTimer
	heartbeatPasses       *passTimer
	passTotalsStarted     chan struct{}
	passTotalsStartedOnce sync.Once
	proxyErrors           *proxyErrorLog
}

type cachedBoot struct {
	boot  Boot
	found bool
	until time.Time
}

type verdictKey struct{}

// New makes an edge; it needs a token, an upstream with no path and a boot
// reader.
func New(cfg Config) (*Edge, error) {
	if cfg.Token == "" || cfg.Upstream == nil || cfg.Upstream.Host == "" || cfg.Boots == nil {
		return nil, errors.New("edge: a token, an upstream with a host and a boot reader")
	}
	if cfg.Upstream.Path != "" && cfg.Upstream.Path != "/" {
		return nil, errors.New("edge: the upstream is a host, not a path")
	}
	if cfg.BootTTL <= 0 {
		cfg.BootTTL = 10 * time.Minute
	}
	if cfg.BootWait < 0 {
		return nil, fmt.Errorf("edge: boot wait %v must not be negative", cfg.BootWait)
	}
	if cfg.BootWait == 0 {
		cfg.BootWait = DefaultBootWait
	}
	if cfg.BootAttempt < 0 || cfg.BootAttempt >= cfg.BootWait {
		return nil, fmt.Errorf("edge: boot attempt %v must be 0 or under boot wait %v",
			cfg.BootAttempt, cfg.BootWait)
	}
	if cfg.AsyncTicketTimeout == 0 {
		cfg.AsyncTicketTimeout = DefaultAsyncTicketTimeout
	}
	if cfg.AsyncTicketGrace == 0 {
		cfg.AsyncTicketGrace = DefaultAsyncTicketGrace
	}
	if cfg.AsyncTicketTimeout <= 0 || cfg.AsyncTicketGrace < 0 {
		return nil, errors.New("edge: invalid async ticket budgets")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	if cfg.Transport == nil {
		cfg.Transport = NewTransport(nil)
	}
	defaultLog := cfg.Logf == nil
	timingLogf := cfg.Logf
	if defaultLog {
		cfg.Logf = log.Printf
		// Write pass timing and proxy error lines through a logger of their
		// own so a blocked timing write never holds the standard logger's
		// mutex that net/http's own logging takes.
		timingLogf = log.New(log.Writer(), log.Prefix(), log.Flags()).Printf
	}
	var proc [8]byte
	if _, err := rand.Read(proc[:]); err != nil {
		return nil, err
	}
	process := hex.EncodeToString(proc[:])
	startedMS := cfg.Clock().UnixMilli()
	e := &Edge{
		cfg:               cfg,
		process:           process,
		boots:             map[string]cachedBoot{},
		passes:            newPassTimer(timingLogf, cfg.Clock, process, startedMS, cfg.ShadowEvery),
		settlePasses:      newSettlePassTimer(timingLogf, cfg.Clock, process, startedMS, cfg.ShadowEvery),
		heartbeatPasses:   newHeartbeatPassTimer(timingLogf, cfg.Clock, process, startedMS, cfg.ShadowEvery),
		passTotalsStarted: make(chan struct{}),
		proxyErrors:       newProxyErrorLog(timingLogf, proxyErrorQueue),
	}
	transport := tracedTransport{base: cfg.Transport}
	if cfg.Snapshot.URL != nil {
		p, err := newPoller(cfg.Snapshot, cfg.Upstream, cfg.Token, transport, cfg.Clock, cfg.Logf)
		if err != nil {
			return nil, err
		}
		e.poller = p
		if cfg.Snapshot.Shadow {
			e.shadow = newShadow(cfg.Logf, cfg.Clock, cfg.ShadowEvery)
		}
	} else if cfg.Snapshot.Shadow {
		return nil, errors.New("edge: the shadow compares against a routing snapshot, which needs its URL")
	}
	if cfg.Policy.URL != nil {
		p, err := newPolicyPoller(cfg.Policy, cfg.Upstream, cfg.Token, transport, cfg.Clock, cfg.Logf)
		if err != nil {
			return nil, err
		}
		e.policy = p
	}
	if cfg.DecideShadow != nil {
		if cfg.Snapshot.URL == nil || cfg.Policy.URL == nil {
			return nil, errors.New("edge: the decide shadow decides from a routing snapshot and an edge policy, " +
				"which need their URLs")
		}
		full, err := newFullShadow(*cfg.DecideShadow, cfg.Logf, cfg.Clock, cfg.ShadowEvery)
		if err != nil {
			return nil, err
		}
		e.full = full
	}
	if d := cfg.Decide; d != nil {
		if cfg.Snapshot.URL == nil || cfg.Policy.URL == nil {
			return nil, errors.New("edge: the decide path decides from a routing snapshot and an edge policy, " +
				"which need their URLs")
		}
		if d.Cache == nil || d.Decides == nil || d.Rows == nil {
			return nil, errors.New("edge: the decide path needs its cache, the decide table and the rows")
		}
		if d.CacheWait < 0 || d.CacheWait > MaxCacheWait {
			return nil, fmt.Errorf("edge: the decide path's cache wait is 0 to %v, not %v", MaxCacheWait, d.CacheWait)
		}
		if _, ok := d.Cache.(KeyCacheWaiter); d.CacheWait > 0 && !ok {
			return nil, errors.New("edge: the decide path's cache wait needs a cache that can wait for a read")
		}
		e.decider = newDecider(*d, cfg.Logf, cfg.Clock, cfg.ShadowEvery)
		e.decider.ticketGrace = cfg.AsyncTicketGrace
		u := *cfg.Upstream
		u.Path, u.RawPath, u.RawQuery, u.Fragment = ticketPath, "", "", ""
		tickets, err := newTicketClient(&u, cfg.Upstream, cfg.Token, transport)
		if err != nil {
			return nil, err
		}
		e.tickets = tickets
	}
	if s := cfg.Settles; s != nil {
		if cfg.Snapshot.URL == nil || cfg.Policy.URL == nil {
			return nil, errors.New("edge: settles needs the routing snapshot and edge policy URLs")
		}
		if s.Rows == nil || s.Records == nil {
			return nil, errors.New("edge: settles needs its row and record readers")
		}
		sc := *s
		if sc.LogDiff == nil && defaultLog {
			// log.Printf prepends a timestamp, which hides journald's <3>
			// priority prefix; write difference lines directly to log.Writer().
			sc.LogDiff = func(line string) { fmt.Fprintln(log.Writer(), "<3>"+line) }
		}
		settles, err := newSettles(sc, cfg.Clock, cfg.Logf, cfg.ShadowEvery)
		if err != nil {
			return nil, err
		}
		// Share one process id across the settles' and pass timers' totals lines.
		settles.process = process
		e.settles = settles
	}
	if h := cfg.Heartbeats; h != nil {
		if cfg.Snapshot.URL == nil || cfg.Policy.URL == nil {
			return nil, errors.New("edge: heartbeats needs the routing snapshot and edge policy URLs")
		}
		if h.Rows == nil {
			return nil, errors.New("edge: heartbeats needs its row reader")
		}
		hc := *h
		if hc.LogDiff == nil && defaultLog {
			hc.LogDiff = func(line string) { fmt.Fprintln(log.Writer(), "<3>"+line) }
		}
		heartbeats, err := newHeartbeats(hc, cfg.Clock, cfg.Logf, cfg.ShadowEvery)
		if err != nil {
			return nil, err
		}
		e.heartbeats = heartbeats
	}
	upstream := *cfg.Upstream
	upstream.Path, upstream.RawPath = "", ""
	e.proxy = &httputil.ReverseProxy{
		// The transport is the configured one; an authorize's, settle's or
		// heartbeat's pass carries the hooks that time it (pass_timing.go).
		Transport: transport,
		// Buffer proxy errors off the request path so a blocked destination
		// or the standard logger's mutex never holds a request.
		ErrorLog: log.New(e.proxyErrors, "", 0),
		// Every write reaches the enclave as Python made it, so a response
		// Python streams is streamed.
		FlushInterval: -1,
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(&upstream)
			r.Out.Host = upstream.Host
			// The query as it came: the proxy drops parameters it cannot
			// parse (a semicolon) before Rewrite, and Python, not the edge,
			// reads the query, so it must see what the enclave sent.
			r.Out.URL.RawQuery = r.In.URL.RawQuery
			// The verdict goes on after the hop-by-hop headers are dropped,
			// so a caller's `Connection: X-TR-Edge-Boot` cannot remove it.
			r.Out.Header.Del(VerdictHeader)
			if v, ok := r.In.Context().Value(verdictKey{}).(Verdict); ok {
				r.Out.Header.Set(VerdictHeader, string(v))
			}
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, _ error) {
			if p, ok := r.Context().Value(decidePassedKey{}).(decidePassed); ok {
				e.decider.answeredUpstream(p)
			}
			if call, ok := r.Context().Value(shadowKey{}).(*shadowCall); ok {
				e.shadow.submit(comparison{call: call, passed: "python was not reached"})
			}
			if job, ok := r.Context().Value(fullKey{}).(*fullJob); ok {
				job.deliver(pyAnswer{why: "not_reached"})
			}
			if job, ok := r.Context().Value(settleJobKey{}).(*settleJob); ok {
				job.deliver(settleAnswer{missing: true})
			}
			if job, ok := r.Context().Value(heartbeatJobKey{}).(*heartbeatJob); ok {
				job.deliver(heartbeatAnswer{missing: true})
			}
			if hbusy, ok := r.Context().Value(heartbeatBusyKey{}).(*heartbeatBusy); ok {
				e.heartbeats.observeBusyStatus(http.StatusBadGateway, hbusy)
			}
			answer(w, http.StatusBadGateway, "The control plane was not reached; retry", "bad_gateway")
		},
		// A redirect Python builds names the upstream, which the caller
		// cannot reach: it is given back under the authority the caller used.
		ModifyResponse: func(resp *http.Response) error {
			if resp.Request != nil {
				if p, ok := resp.Request.Context().Value(decidePassedKey{}).(decidePassed); ok {
					e.decider.answeredUpstream(p)
				}
				scope, job := e.evictionFor(resp)
				// The comparator reads a copy of the bytes as they pass;
				// the status, the headers and the bytes are Python's.
				if call, ok := resp.Request.Context().Value(shadowKey{}).(*shadowCall); ok {
					e.shadow.tapResponse(resp, call)
				}
				if job != nil {
					e.full.tapFull(resp, job, scope)
				}
				if sjob, ok := resp.Request.Context().Value(settleJobKey{}).(*settleJob); ok {
					e.settles.tapResponse(resp, sjob)
				}
				if hjob, ok := resp.Request.Context().Value(heartbeatJobKey{}).(*heartbeatJob); ok {
					e.heartbeats.tapResponse(resp, hjob)
				}
				if hbusy, ok := resp.Request.Context().Value(heartbeatBusyKey{}).(*heartbeatBusy); ok {
					e.heartbeats.observeBusyStatus(resp.StatusCode, hbusy)
				}
			}
			location := resp.Header.Get("Location")
			if location == "" || resp.Request == nil {
				return nil
			}
			target, err := url.Parse(location)
			if err != nil || target.Host != upstream.Host {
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
	return e, nil
}

// callerAuthority is the scheme and host the caller used, carried in the
// request's context for a redirect's rewrite.
type callerAuthority struct{ scheme, host string }

type callerKey struct{}

func withCaller(r *http.Request) context.Context {
	scheme := "http"
	if r.TLS != nil || asciiEqualFold(r.Header.Get("X-Forwarded-Proto"), "https") {
		scheme = "https"
	}
	return context.WithValue(r.Context(), callerKey{}, callerAuthority{scheme: scheme, host: r.Host})
}

// answer writes an error in the control plane's envelope (errors.py,
// error_body), so the enclave decodes it as it decodes Python's.
func answer(w http.ResponseWriter, code int, message, kind string) {
	body, _ := json.Marshal(map[string]any{"error": map[string]any{
		"code": code, "message": message, "type": kind, "source": "router",
	}})
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", fmt.Sprint(len(body)))
	w.WriteHeader(code)
	_, _ = w.Write(body)
}

// ServeHTTP answers the balancer's health check from the node's state and
// passes other requests to Python with the edge's verdict in VerdictHeader.
// A request without the internal token is passed as it is,
// for Python's own 401, and reads nothing here. The enclave's requests
// are JSON bodies with no trailers; the edge carries none.
func (e *Edge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/internal/gateway/edge/health" {
		code, body := http.StatusOK, `{"status":"serving"}`
		if e.cfg.Serving != nil && !e.cfg.Serving() {
			code, body = http.StatusServiceUnavailable, `{"status":"leaving"}`
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		_, _ = io.WriteString(w, body)
		return
	}
	if r.Host == "" {
		// Every caller names a host (the load balancer's); a redirect for
		// one that did not has no form that keeps its authority.
		answer(w, http.StatusBadRequest, "A Host header is required", "bad_request")
		return
	}
	r = r.WithContext(withCaller(r))
	// r is the context's copy: the server's own request keeps its body.
	if r.ContentLength > 0 && r.Body != nil && r.Body != http.NoBody {
		r.Body = &callerBody{ReadCloser: r.Body, hasLength: true, left: r.ContentLength}
	}
	if !e.tokenOK(r) {
		e.proxy.ServeHTTP(w, r)
		return
	}
	var pass *passTrace
	if r.Method == http.MethodPost && r.URL.Path == settlePath {
		pass = e.settlePasses.start(r)
		if e.settles != nil && e.handleSettle(w, r, pass) {
			return
		}
	}
	if r.Method == http.MethodPost && r.URL.Path == heartbeatPath {
		pass = e.heartbeatPasses.start(r)
		if e.heartbeats != nil && e.handleHeartbeat(w, r, pass) {
			return
		}
	}
	// An authorize to compare, when the shadow is on and a snapshot held;
	// the decide shadow's and the decide path's one clock reading for it
	// (decision 15), and its arrival for the decide path's budgets.
	call := e.begin(r)
	var at time.Time
	arrived := time.Now()
	if e.full != nil || e.decider != nil {
		at = e.cfg.Clock()
	}
	// An authorize's pass to Python is timed from its arrival; a settle or
	// heartbeat that fell through from its branch keeps its own trace.
	if pass == nil {
		pass = e.passes.start(r)
	}
	headers := r.Header.Values(BootHeader)
	// A boot header the request names as hop-by-hop (`Connection:
	// X-TR-Boot-Auth`) is dropped by the proxy: Python sees none.
	if len(headers) == 0 || listedAsHopByHop(r.Header, BootHeader) {
		e.passedUnread(r, BootSeen{Verdict: Absent})
		out := r.WithContext(context.WithValue(r.Context(), verdictKey{}, Absent))
		if call != nil {
			out = e.shadow.attach(call, out, Absent, nil)
		}
		out = e.beginFull(out, at, nil, BootSeen{Verdict: Absent})
		e.forward(w, out, pass)
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, maxBody+1))
	// The end of the body's read, and below of the boot check: the marks
	// that tell a slow pass's time at the edge apart (edgeMarks).
	read := time.Now()
	if err != nil {
		answer(w, http.StatusBadRequest, "The request body could not be read", "bad_request")
		return
	}
	if len(body) > maxBody {
		// The rest streams after what was read; the length declared stays
		// declared, since the body is the same.
		e.passedUnread(r, BootSeen{Verdict: Unchecked})
		out := r.Clone(context.WithValue(r.Context(), verdictKey{}, Unchecked))
		out.Body = io.NopCloser(io.MultiReader(bytes.NewReader(body), r.Body))
		if call != nil {
			e.shadow.submit(comparison{call: call, passed: "the request body is over the comparator's bound"})
		}
		out = e.beginFull(out, at, nil, BootSeen{Verdict: Unchecked})
		e.forward(w, out, pass)
		return
	}
	// The path as the proxy sends it and Python reads it: an empty one (a
	// request target in absolute form) is the root.
	path := r.URL.Path
	if path == "" {
		path = "/"
	}
	seen := BootSeen{Verdict: Unchecked}
	if printableASCII(path) {
		seen = e.verdictOf(r.Context(), headers, r.Method, path, body)
	}
	checked := time.Now()
	verdict := seen.Verdict
	ctx := context.WithValue(r.Context(), verdictKey{}, verdict)
	if e.decider != nil && r.Method == http.MethodPost && authorizeRoutes[r.URL.Path] {
		answered, passed := e.decide(w, r, at, edgeMarks{arrived: arrived, read: read, checked: checked}, body, seen)
		if answered {
			return
		}
		ctx = context.WithValue(ctx, decidePassedKey{}, passed)
		// The pass mix is handed to the decide path's mix worker once the
		// forward has returned (or broken off), never before it: a send that
		// never waits, so the attribution's reads hold neither this
		// goroutine nor the connection it serves.
		defer e.decider.handOff(passed.mix)
	}
	out := r.Clone(ctx)
	out.Body = io.NopCloser(bytes.NewReader(body))
	out.ContentLength = int64(len(body))
	if call != nil {
		out = e.shadow.attach(call, out, verdict, body)
	}
	out = e.beginFull(out, at, body, seen)
	e.forward(w, out, pass)
}

// evictionFor starts reading what Python's answer says the cache holds
// stale (readAnswerScope), once, for the decide path when it passed the
// request and for the decide shadow when it follows it (job, nil when it
// does not; a job the shadow has given up on is not followed): the decide
// path evicts when the scope is known, and the shadow's job is handed it
// with the answer. The body passes on as it comes; nil when neither reads.
func (e *Edge) evictionFor(resp *http.Response) (*answerScope, *fullJob) {
	ctx := resp.Request.Context()
	p, passed := ctx.Value(decidePassedKey{}).(decidePassed)
	job, followed := ctx.Value(fullKey{}).(*fullJob)
	followed = followed && !job.isAbandoned()
	if !passed && !followed {
		return nil, nil
	}
	var onDone func(evictScope)
	if passed {
		onDone = func(s evictScope) { e.decider.evict(s, p) }
	}
	scope := readAnswerScope(resp, onDone)
	if !followed {
		job = nil
	}
	return scope, job
}

// maxPostHandlerReadBytes matches net/http's maxPostHandlerReadBytes
// (src/net/http/server.go): the most unread request body the HTTP/1 server
// will discard before writing response headers to keep a connection alive.
const maxPostHandlerReadBytes = 256 << 10

// callerBody tracks an incoming request body's remaining declared length and
// state (ended, closed, failed), and for a declared length ends there for
// every reader on the edge: a read past the length is io.EOF, and the
// server's body is not read again.
//
// The proxy's transport, having sent the declared length, reads the body
// once more to find its end, and that read can come after Python's first
// bytes went out. As the answer's headers are written, the HTTP/1 server
// reads what is left of its body and closes it; a read of the server's
// body after that fails, and the transport closes the connection the
// answer is still streaming on, cutting the answer short. Full duplex
// would keep the body open, but it also gives up the server's rule that a
// body which failed to read (a malformed chunk) closes the connection
// after the answer, so the bytes after it are never read as a request.
//
// For a timed pass, forward installs passResponseWriter so any remaining
// HTTP/1 request body that Go's server would drain before writing final
// headers is drained first through the pass's timedBody. That keeps the
// caller's body wait in body_ms instead of added while preserving Go's
// connection reuse and 100 Continue rules.
type callerBody struct {
	io.ReadCloser
	hasLength bool

	// readMu serializes Read calls so left and the underlying reader stay
	// consistent when the transport and pre-header drain overlap.
	readMu sync.Mutex

	// mu guards left, ended, closed and failed; it is never held across I/O.
	mu     sync.Mutex
	left   int64
	ended  bool
	closed bool
	failed bool
}

func (b *callerBody) Read(p []byte) (int, error) {
	b.readMu.Lock()
	defer b.readMu.Unlock()

	b.mu.Lock()
	if b.hasLength {
		if b.left <= 0 {
			b.ended = true
			b.mu.Unlock()
			return 0, io.EOF
		}
		if int64(len(p)) > b.left {
			p = p[:b.left]
		}
	}
	b.mu.Unlock()

	n, err := b.ReadCloser.Read(p)

	b.mu.Lock()
	if errors.Is(err, http.ErrBodyReadAfterClose) {
		b.closed = true
	} else if b.hasLength {
		b.left -= int64(n)
		if b.left <= 0 && (err == nil || err == io.EOF) {
			b.ended = true
		} else if err != nil {
			b.failed = true
		}
	} else if err == io.EOF {
		b.ended = true
	} else if err != nil {
		b.failed = true
	}
	b.mu.Unlock()
	return n, err
}

func (b *callerBody) Close() error {
	err := b.ReadCloser.Close()
	b.mu.Lock()
	b.closed = true
	if err != nil {
		b.failed = true
	}
	b.mu.Unlock()
	return err
}

func (b *callerBody) state() (hasLength bool, left int64, ended, closed, failed bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.hasLength, b.left, b.ended, b.closed, b.failed
}

// headerHasToken reports whether token (lowercase ASCII) appears in v with
// HTTP space, tab or comma boundaries, matching net/http's hasToken.
func headerHasToken(v, token string) bool {
	if len(token) > len(v) || token == "" {
		return false
	}
	if v == token {
		return true
	}
	for sp := 0; sp <= len(v)-len(token); sp++ {
		if sp > 0 && v[sp-1] != ' ' && v[sp-1] != ',' && v[sp-1] != '\t' {
			continue
		}
		end := sp + len(token)
		if end != len(v) && v[end] != ' ' && v[end] != ',' && v[end] != '\t' {
			continue
		}
		if asciiEqualFold(v[sp:end], token) {
			return true
		}
	}
	return false
}

func validContentLength(cl string) bool {
	if cl == "" {
		return false
	}
	v, err := strconv.ParseInt(cl, 10, 64)
	return err == nil && v >= 0
}

// passResponseWriter wraps the ResponseWriter for a timed pass. Before the
// first final (non-1xx) HTTP/1 response header is written, it drains any
// remaining caller body through the pass's timedBody by the same rule
// net/http's chunkWriter.writeHeader applies, so body waits land in body_ms
// rather than added while keeping main's connection reuse and 100 Continue
// behavior. On every timed pass it also records failed writes and flushes to
// the caller so finish counts the pass aborted with the caller gone (not cut)
// even if the proxy discards a flush error or the failure arrives before
// context cancellation.
type passResponseWriter struct {
	http.ResponseWriter
	pass                *passTrace
	reqProtoMajor       int
	reqProtoAtLeast11   bool
	reqWants10KeepAlive bool
	reqWantsClose       bool
	reqExpectsContinue  bool
	reqIsHEAD           bool
	reqIsCONNECT        bool
	done                bool
}

func newPassResponseWriter(w http.ResponseWriter, r *http.Request, pass *passTrace) *passResponseWriter {
	return &passResponseWriter{
		ResponseWriter:      w,
		pass:                pass,
		reqProtoMajor:       r.ProtoMajor,
		reqProtoAtLeast11:   r.ProtoAtLeast(1, 1),
		reqWants10KeepAlive: r.ProtoMajor == 1 && r.ProtoMinor == 0 && headerHasToken(r.Header.Get("Connection"), "keep-alive"),
		reqWantsClose:       r.Close || headerHasToken(r.Header.Get("Connection"), "close"),
		reqExpectsContinue:  r.ProtoAtLeast(1, 1) && pass.caller != nil && headerHasToken(r.Header.Get("Expect"), "100-continue"),
		reqIsHEAD:           r.Method == http.MethodHead,
		reqIsCONNECT:        r.Method == http.MethodConnect,
	}
}

func (w *passResponseWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *passResponseWriter) shouldDrainBody(code int) bool {
	if w.reqProtoMajor != 1 || w.pass.caller == nil || w.pass.callerTimed == nil {
		return false
	}
	if w.reqIsCONNECT || w.reqExpectsContinue {
		return false
	}
	closeAfterReply := false
	if w.reqWants10KeepAlive {
		hasCL := validContentLength(w.Header().Get("Content-Length"))
		bodyAllowed := code != http.StatusNoContent && code != http.StatusNotModified
		if !(w.reqIsHEAD || hasCL || !bodyAllowed) {
			closeAfterReply = true
		}
	} else if !w.reqProtoAtLeast11 || w.reqWantsClose {
		closeAfterReply = true
	}
	if w.Header().Get("Connection") == "close" {
		closeAfterReply = true
	}
	return !closeAfterReply
}

func (w *passResponseWriter) drainBody(code int) {
	if !w.shouldDrainBody(code) {
		return
	}
	hasLength, left, ended, closed, failed := w.pass.caller.state()
	switch {
	case ended, closed:
		return
	case failed:
		w.Header().Set("Connection", "close")
		return
	case hasLength && left >= maxPostHandlerReadBytes:
		// Go's server sees unreadDataSizeLocked() >= maxPostHandlerReadBytes
		// and closes the connection without reading the body.
		return
	}
	_, err := io.CopyN(io.Discard, w.pass.callerTimed, maxPostHandlerReadBytes+1)
	switch {
	case err == nil:
		// More than maxPostHandlerReadBytes remained. Close the connection as
		// Go's server does so cw.writeHeader does not drain another window.
		w.Header().Set("Connection", "close")
	case errors.Is(err, http.ErrBodyReadAfterClose):
		// Body was already closed; Go's server checks closed and !sawEOF.
	case err == io.EOF:
		// The remaining body reached its end through timedBody; Go's server
		// sees sawEOF and reuses the connection as on main.
	default:
		// A read error occurred while draining; close the connection as Go's
		// server does.
		w.Header().Set("Connection", "close")
	}
}

func (w *passResponseWriter) WriteHeader(code int) {
	if !w.done && (code < 100 || code >= 200) {
		w.done = true
		w.drainBody(code)
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *passResponseWriter) Write(p []byte) (int, error) {
	if !w.done {
		w.WriteHeader(http.StatusOK)
	}
	n, err := w.ResponseWriter.Write(p)
	if err != nil || n < len(p) {
		w.pass.markCallerWriteFailed()
	}
	return n, err
}

func (w *passResponseWriter) FlushError() error {
	err := http.NewResponseController(w.ResponseWriter).Flush()
	if err != nil && !errors.Is(err, http.ErrNotSupported) {
		w.pass.markCallerWriteFailed()
	}
	return err
}

// Run polls the routing snapshot and the edge policy and runs the shadow
// comparator, the decide shadow, the decide path (their decide copies and
// counts), the settles' and heartbeats' counts, and the pass timers' running
// totals writer, each on its own goroutine, until ctx ends. ServeHTTP never
// waits for any.
func (e *Edge) Run(ctx context.Context) {
	var runs []func(context.Context)
	if e.passes != nil || e.settlePasses != nil || e.heartbeatPasses != nil {
		runs = append(runs, e.runPassTotals)
	}
	if e.poller != nil {
		runs = append(runs, e.poller.run)
	}
	if e.shadow != nil {
		runs = append(runs, e.shadow.run)
	}
	if e.policy != nil {
		runs = append(runs, e.policy.run)
	}
	if e.full != nil {
		runs = append(runs, e.full.run)
	}
	if e.decider != nil {
		runs = append(runs, e.decider.run)
	}
	if e.settles != nil {
		runs = append(runs, e.settles.run)
	}
	if e.heartbeats != nil {
		runs = append(runs, e.heartbeats.run)
	}
	var wg sync.WaitGroup
	for _, run := range runs {
		wg.Add(1)
		go func() {
			defer wg.Done()
			run(ctx)
		}()
	}
	wg.Wait()
}

// listedAsHopByHop: the Connection header names the header, so the proxy
// drops it before Python sees the request.
func listedAsHopByHop(h http.Header, name string) bool {
	for _, value := range h.Values("Connection") {
		for _, token := range strings.Split(value, ",") {
			// Trimmed as the proxy trims the tokens it drops (ASCII
			// whitespace only), so the edge sees what the proxy will see.
			if asciiEqualFold(textproto.TrimString(token), name) {
				return true
			}
		}
	}
	return false
}

// asciiEqualFold compares case-insensitively over ASCII letters alone, as
// HTTP does (strings.EqualFold folds Unicode too, so a long s or a Kelvin
// sign would match a header name the proxy keeps apart).
func asciiEqualFold(a, b string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := 0; i < len(a); i++ {
		x, y := a[i], b[i]
		if 'A' <= x && x <= 'Z' {
			x += 'a' - 'A'
		}
		if 'A' <= y && y <= 'Z' {
			y += 'a' - 'A'
		}
		if x != y {
			return false
		}
	}
	return true
}

// printableASCII: every byte of the decoded path is printable ASCII, which
// the enclave's paths are; beyond that, Python's server decodes by its own
// rules (replacement characters, control characters) the edge does not
// repeat, and the verdict is Unchecked.
func printableASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x20 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

// tokenOK reads the token as require_internal_gateway does: a bearer token
// first, then the header.
func (e *Edge) tokenOK(r *http.Request) bool {
	supplied := ""
	if auth := forPython(r.Header, "Authorization"); len(auth) >= 7 && strings.EqualFold(auth[:7], "bearer ") {
		supplied = trimPythonSpace(auth[7:])
	}
	if supplied == "" {
		supplied = forPython(r.Header, TokenHeader)
	}
	return supplied != "" && subtle.ConstantTimeCompare([]byte(supplied), []byte(e.cfg.Token)) == 1
}

// forPython is a header's first value as Python will see it: none when the
// request names the header as hop-by-hop, since the proxy drops it.
func forPython(h http.Header, name string) string {
	if listedAsHopByHop(h, name) {
		return ""
	}
	return h.Get(name)
}

// verdict checks a boot header against the request it signs.
func (e *Edge) verdict(ctx context.Context, headers []string, method, path string, body []byte) Verdict {
	return e.verdictOf(ctx, headers, method, path, body).Verdict
}

// verdictOf is verdict with the boot it read: the decide pipeline tells an
// Invalid verdict's causes apart (boot.signature, boot.missing,
// boot.unverified) and gates on the boot's digest and heartbeat
// declaration, without a read of its own.
func (e *Edge) verdictOf(ctx context.Context, headers []string, method, path string, body []byte) BootSeen {
	if len(headers) != 1 {
		return BootSeen{Verdict: Invalid}
	}
	kid, sig, ok := ParseBootHeader(headers[0])
	if !ok {
		return BootSeen{Verdict: Invalid}
	}
	boot, found, err := e.boot(ctx, kid)
	if err != nil {
		return BootSeen{Verdict: Unread, Kid: kid}
	}
	seen := BootSeen{Verdict: Invalid, Kid: kid, Found: found, Boot: boot}
	if !found || !boot.Verified || boot.Kid != kid || len(boot.PublicKey) != ed25519.PublicKeySize {
		return seen
	}
	if !ed25519.Verify(boot.PublicKey, Digest(method, path, body), sig) {
		return seen
	}
	seen.Verdict = Verified
	return seen
}

// boot reads a boot, from the cache within its TTL, else from the reader
// within BootWait. With BootAttempt set, the first try runs under that bound
// inside BootWait, and a timeout while BootWait still has time runs one more
// try under the rest of BootWait.
func (e *Edge) boot(ctx context.Context, kid string) (Boot, bool, error) {
	now := e.cfg.Clock()
	e.mu.Lock()
	c, ok := e.boots[kid]
	e.mu.Unlock()
	if ok && now.Before(c.until) {
		return c.boot, c.found, nil
	}
	ctx, cancel := context.WithTimeout(ctx, e.cfg.BootWait)
	defer cancel()
	var (
		boot  Boot
		found bool
		err   error
	)
	if e.cfg.BootAttempt <= 0 {
		boot, found, err = e.cfg.Boots.Boot(ctx, kid)
	} else {
		actx, acancel := context.WithTimeout(ctx, e.cfg.BootAttempt)
		boot, found, err = e.cfg.Boots.Boot(actx, kid)
		acancel()
		if err != nil && ctx.Err() == nil &&
			(errors.Is(err, context.DeadlineExceeded) || status.Code(err) == codes.DeadlineExceeded) {
			boot, found, err = e.cfg.Boots.Boot(ctx, kid)
		}
	}
	if err != nil {
		return Boot{}, false, err
	}
	ttl := e.cfg.BootTTL
	if !found {
		ttl /= 10
	}
	e.mu.Lock()
	if len(e.boots) >= maxCachedBoots {
		for k, c := range e.boots {
			if !now.Before(c.until) {
				delete(e.boots, k)
			}
		}
	}
	if len(e.boots) < maxCachedBoots {
		// The key is its own string: a substring of the header would keep
		// the whole header, however padded, alive with the entry.
		e.boots[strings.Clone(kid)] = cachedBoot{boot: boot, found: found, until: now.Add(ttl)}
	}
	e.mu.Unlock()
	return boot, found, nil
}

// maxCachedBoots bounds the cache: a fleet has tens of boots, and unknown
// key ids are kept a tenth as long; past the bound, expired entries are
// swept, and if none expired the read is not kept.
const maxCachedBoots = 4096

// ParseBootHeader reads `kid=K,sig=S` as parse_boot_auth_header does: both
// fields once, in any order, nothing else, each part stripped of the
// whitespace Python strips from the header's Latin-1 bytes, S decoded by
// Python's base64url rules.
func ParseBootHeader(value string) (kid string, sig []byte, ok bool) {
	fields := map[string]string{}
	for _, part := range strings.Split(value, ",") {
		name, field, found := strings.Cut(trimPythonSpace(part), "=")
		if !found {
			return "", nil, false
		}
		if _, dup := fields[name]; dup {
			return "", nil, false
		}
		fields[name] = field
	}
	if len(fields) != 2 {
		return "", nil, false
	}
	kid, hasKid := fields["kid"]
	encoded, hasSig := fields["sig"]
	if !hasKid || !hasSig || kid == "" || len(kid) > maxKid || encoded == "" || len(encoded) > maxSig {
		return "", nil, false
	}
	sig, err := pyb64.Decode(encoded)
	if err != nil || len(sig) != ed25519.SignatureSize {
		return "", nil, false
	}
	return kid, sig, true
}

// Digest is what the enclave signs (boot_auth_digest): the SHA-256 of the
// domain, the method in upper case, the path and the SHA-256 of the exact
// body bytes.
func Digest(method, path string, body []byte) []byte {
	bodyDigest := sha256.Sum256(body)
	h := sha256.New()
	h.Write(bootAuthDomain)
	h.Write([]byte(strings.ToUpper(method)))
	h.Write([]byte(path))
	h.Write(bodyDigest[:])
	return h.Sum(nil)
}
