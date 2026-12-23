package edge

import (
	"bufio"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

const token = "internal-token-1"

// pythonVector is boot_auth_digest("post", "/internal/gateway/authorize",
// b'{"a":1}').hex() from src/trusted_router/gateway_boot.py.
const pythonVector = "7408d891ba6811f0bd03e127e94faccb74fb7395460cfbc71d1564abd658f95a"

const (
	authorizePath = "/internal/gateway/authorize"
	authorizeBody = `{"api_key_lookup_hash":"lookup-1","model":"m"}`
)

type boots struct {
	by    map[string]Boot
	reads atomic.Int64
	fail  bool
	slow  time.Duration
}

func (b *boots) Boot(ctx context.Context, kid string) (Boot, bool, error) {
	b.reads.Add(1)
	if b.slow > 0 {
		select {
		case <-ctx.Done():
			return Boot{}, false, ctx.Err()
		case <-time.After(b.slow):
		}
	}
	if b.fail {
		return Boot{}, false, errors.New("spanner away")
	}
	boot, ok := b.by[kid]
	return boot, ok, nil
}

type seen struct {
	method, path, query, verdict, host, body string
	headers                                  http.Header
}

type harness struct {
	edge     *Edge
	server   *httptest.Server
	upstream *httptest.Server
	boots    *boots
	last     *seen
	private  ed25519.PrivateKey
	nowMu    sync.Mutex // the edge reads the clock from its handlers, after a response too
	now      time.Time
	respond  func(w http.ResponseWriter)
}

func (h *harness) clock() time.Time {
	h.nowMu.Lock()
	defer h.nowMu.Unlock()
	return h.now
}

func (h *harness) advance(d time.Duration) {
	h.nowMu.Lock()
	h.now = h.now.Add(d)
	h.nowMu.Unlock()
}

var plainClient = &http.Client{Transport: &http.Transport{DisableCompression: true}}

// dialPatiently gives the edge's own transport a minute to connect, for a
// test over real sockets: its five seconds can pass on a slow machine.
func dialPatiently(e *Edge) {
	e.cfg.Transport.(*http.Transport).DialContext = (&net.Dialer{Timeout: time.Minute}).DialContext
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	h := &harness{now: time.Date(2026, 10, 18, 20, 0, 0, 0, time.UTC)}
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	h.private = private
	h.boots = &boots{by: map[string]Boot{
		"boot-1": {Kid: "boot-1", PublicKey: public, Verified: true},
		"boot-2": {Kid: "boot-2", PublicKey: public, Verified: false},
	}}
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("X-Answer", "python")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":{"code":402}}`))
	}
	h.upstream = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		h.last = &seen{method: r.Method, path: r.URL.Path, query: r.URL.RawQuery, verdict: r.Header.Get(VerdictHeader),
			host: r.Host, body: string(body), headers: r.Header.Clone()}
		h.respond(w)
	}))
	t.Cleanup(h.upstream.Close)
	upstream, _ := url.Parse(h.upstream.URL)
	edge, err := New(Config{Token: token, Upstream: upstream, Boots: h.boots, BootWait: time.Minute,
		Clock: h.clock})
	if err != nil {
		t.Fatal(err)
	}
	dialPatiently(edge)
	h.edge = edge
	h.server = httptest.NewServer(edge)
	t.Cleanup(edge.FlushPasses) // After the server's handlers.
	t.Cleanup(h.server.Close)
	return h
}

func (h *harness) header(kid, method, path string, body []byte) string {
	sig := ed25519.Sign(h.private, Digest(method, path, body))
	return "kid=" + kid + ",sig=" + base64.RawURLEncoding.EncodeToString(sig)
}

func (h *harness) send(t *testing.T, method, path string, body string, headers map[string]string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(method, h.server.URL+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	// The test's own client negotiates nothing either, so what it sees is
	// what the edge sent.
	resp, err := plainClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resp.Body.Close() })
	return resp
}

func (h *harness) signed(t *testing.T, kid, method, path, body string, extra map[string]string) *http.Response {
	t.Helper()
	headers := map[string]string{TokenHeader: token, BootHeader: h.header(kid, method, path, []byte(body))}
	for k, v := range extra {
		headers[k] = v
	}
	return h.send(t, method, path, body, headers)
}

func TestTheEdgesHealthIsItsOwnState(t *testing.T) {
	h := newHarness(t)
	var leaving atomic.Bool
	for _, state := range []struct {
		name    string
		serving func() bool
		code    int
		body    string
	}{
		{"default", nil, http.StatusOK, `{"status":"serving"}`},
		{"serving", func() bool { return !leaving.Load() }, http.StatusOK, `{"status":"serving"}`},
		{"leaving", func() bool { return !leaving.Load() }, http.StatusServiceUnavailable, `{"status":"leaving"}`},
	} {
		h.edge.cfg.Serving = state.serving
		leaving.Store(state.name == "leaving")
		for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodOptions} {
			for _, tok := range []string{"", "wrong", token} {
				resp := h.signed(t, "boot-1", method, "/internal/gateway/edge/health", "", map[string]string{TokenHeader: tok})
				body, _ := io.ReadAll(resp.Body)
				resp.Body.Close()
				if resp.StatusCode != state.code || string(body) != state.body || resp.Header.Get("Content-Type") != "application/json" {
					t.Fatalf("%s, %s: health %d %q, headers %v", state.name, method, resp.StatusCode, body, resp.Header)
				}
			}
		}
	}
	if h.last != nil || h.boots.reads.Load() != 0 {
		t.Fatal("health reached Python or read a boot")
	}
	h.upstream.Close()
	leaving.Store(false)
	resp := h.send(t, http.MethodGet, "/internal/gateway/edge/health", "", nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("health depends on Python: %d", resp.StatusCode)
	}
}

func TestOnlyTheExactHealthPathIsAnsweredHere(t *testing.T) {
	h := newHarness(t)
	h.edge.cfg.Serving = func() bool { return false }
	for _, path := range []string{"/internal/gateway/edge/healthz", "/internal/gateway/edge/health/"} {
		resp := h.signed(t, "boot-1", http.MethodGet, path, "", nil)
		if resp.StatusCode != http.StatusPaymentRequired || h.last == nil || h.last.path != path || h.last.verdict != string(Verified) {
			t.Fatalf("%s was not passed with its verdict: %d %+v", path, resp.StatusCode, h.last)
		}
		resp.Body.Close()
		resp = h.send(t, http.MethodGet, path, "", nil)
		if resp.StatusCode != http.StatusPaymentRequired || h.last.path != path || h.last.verdict != "" {
			t.Fatalf("%s without a token was not passed unchanged: %d %+v", path, resp.StatusCode, h.last)
		}
		resp.Body.Close()
	}
}

func TestAVerifiedBootsRequestPassesWithItsVerdictAndPythonsAnswer(t *testing.T) {
	h := newHarness(t)
	resp := h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, map[string]string{"Content-Type": "application/json"})
	if resp.StatusCode != http.StatusPaymentRequired || resp.Header.Get("X-Answer") != "python" {
		t.Fatalf("python's answer was not passed: %d %v", resp.StatusCode, resp.Header)
	}
	answer, _ := io.ReadAll(resp.Body)
	if string(answer) != `{"error":{"code":402}}` {
		t.Fatalf("python's body was not passed: %q", answer)
	}
	if h.last.verdict != string(Verified) || h.last.method != http.MethodPost || h.last.path != authorizePath ||
		h.last.body != authorizeBody || h.last.headers.Get(BootHeader) == "" || h.last.headers.Get(TokenHeader) != token ||
		h.last.headers.Get("Content-Type") != "application/json" {
		t.Fatalf("the request was not passed as it came: %+v", h.last)
	}
}

func TestTheQueryAndAnEscapedPathPassAsTheyCame(t *testing.T) {
	h := newHarness(t)
	path := "/internal/gateway/authorizations/gwa%2F1/disposition"
	resp := h.send(t, http.MethodGet, path+"?x=1&y=2", "", map[string]string{TokenHeader: token})
	if resp.StatusCode != http.StatusPaymentRequired || h.last.query != "x=1&y=2" || h.last.verdict != string(Absent) {
		t.Fatalf("the query: %d %+v", resp.StatusCode, h.last)
	}
}

func TestEveryWayABootSignatureFailsHasItsVerdict(t *testing.T) {
	h := newHarness(t)
	body := authorizeBody
	good := h.header("boot-1", http.MethodPost, authorizePath, []byte(body))
	cases := []struct {
		name, header string
		want         Verdict
	}{
		{"verified", good, Verified},
		{"another body", h.header("boot-1", http.MethodPost, authorizePath, []byte(`{"api_key_lookup_hash":"other"}`)), Invalid},
		{"another path", h.header("boot-1", http.MethodPost, heartbeatPath, []byte(body)), Invalid},
		{"another method", h.header("boot-1", http.MethodGet, authorizePath, []byte(body)), Invalid},
		{"unknown boot", h.header("boot-9", http.MethodPost, authorizePath, []byte(body)), Invalid},
		{"unverified boot", h.header("boot-2", http.MethodPost, authorizePath, []byte(body)), Invalid},
		{"malformed", "kid=boot-1", Invalid},
		{"duplicate field", "kid=boot-1,kid=boot-1,sig=AA", Invalid},
		{"short signature", "kid=boot-1,sig=AAAA", Invalid},
		{"signature with stray padding", good + "===", Invalid},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			resp := h.send(t, http.MethodPost, authorizePath, body, map[string]string{TokenHeader: token, BootHeader: c.header})
			if resp.StatusCode != http.StatusPaymentRequired {
				t.Fatalf("not passed: %d", resp.StatusCode)
			}
			if h.last.verdict != string(c.want) {
				t.Fatalf("verdict %q, want %q", h.last.verdict, c.want)
			}
		})
	}
}

func TestASignatureInTheStandardAlphabetVerifiesAsItDoesInPython(t *testing.T) {
	h := newHarness(t)
	sig := ed25519.Sign(h.private, Digest(http.MethodPost, authorizePath, []byte(authorizeBody)))
	for _, encoded := range []string{base64.StdEncoding.EncodeToString(sig), base64.RawStdEncoding.EncodeToString(sig),
		base64.URLEncoding.EncodeToString(sig)} {
		h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{TokenHeader: token, BootHeader: "kid=boot-1,sig=" + encoded})
		if h.last.verdict != string(Verified) {
			t.Fatalf("%s: %q", encoded, h.last.verdict)
		}
	}
}

func TestTwoBootHeadersAreInvalidAsPythonReadsThem(t *testing.T) {
	h := newHarness(t)
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
	req.Header.Set(TokenHeader, token)
	req.Header.Add(BootHeader, h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)))
	req.Header.Add(BootHeader, h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody)))
	resp, err := plainClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if h.last.verdict != string(Invalid) || len(h.last.headers.Values(BootHeader)) != 2 {
		t.Fatalf("two headers: %q, passed %d", h.last.verdict, len(h.last.headers.Values(BootHeader)))
	}
}

func TestAGetIsSignedOverAnEmptyBody(t *testing.T) {
	h := newHarness(t)
	path := "/internal/gateway/authorizations/gwa-1/disposition"
	resp := h.signed(t, "boot-1", http.MethodGet, path, "", nil)
	if resp.StatusCode != http.StatusPaymentRequired || h.last.verdict != string(Verified) || h.last.method != http.MethodGet {
		t.Fatalf("a signed GET: %d %+v", resp.StatusCode, h.last)
	}
}

func TestTheTokenIsReadAsPythonReadsIt(t *testing.T) {
	h := newHarness(t)
	boot := h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody))
	// Without the token, or with a wrong one: passed untouched, nothing read.
	for _, headers := range []map[string]string{
		{BootHeader: boot},
		{TokenHeader: "wrong", BootHeader: boot},
		// A bearer token is read first: a wrong one is not rescued by the header.
		{"Authorization": "Bearer wrong", TokenHeader: token, BootHeader: boot},
	} {
		resp := h.send(t, http.MethodPost, authorizePath, authorizeBody, headers)
		if resp.StatusCode != http.StatusPaymentRequired || h.last.verdict != "" || h.boots.reads.Load() != 0 {
			t.Fatalf("%v: %d verdict %q reads %d", headers, resp.StatusCode, h.last.verdict, h.boots.reads.Load())
		}
	}
	// The right bearer token with a wrong header is the token, as in Python.
	h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{"Authorization": "Bearer " + token, TokenHeader: "wrong", BootHeader: boot})
	if h.last.verdict != string(Verified) {
		t.Fatalf("a bearer token: verdict %q", h.last.verdict)
	}
}

func TestACallerCannotForgeOrSuppressTheVerdict(t *testing.T) {
	h := newHarness(t)
	h.send(t, http.MethodPost, authorizePath, `{}`, map[string]string{TokenHeader: token, VerdictHeader: "verified"})
	if h.last.verdict != string(Absent) {
		t.Fatalf("a forged verdict: %q", h.last.verdict)
	}
	h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, map[string]string{"Connection": "close, " + VerdictHeader})
	if h.last.verdict != string(Verified) {
		t.Fatalf("a suppressed verdict: %q", h.last.verdict)
	}
}

func TestABootReaderThatIsAwayOrSlowLeavesTheVerdictUnread(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h := &harness{now: time.Date(2026, 10, 18, 20, 0, 0, 0, time.UTC)}
		public, private, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		h.private = private
		h.boots = &boots{by: map[string]Boot{"boot-1": {Kid: "boot-1", PublicKey: public, Verified: true}}}
		var verdict atomic.Value
		upstream, upPipe := newPipeServer(10030, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			verdict.Store(r.Header.Get(VerdictHeader))
			w.WriteHeader(http.StatusPaymentRequired)
		}))
		tr := &http.Transport{DisableCompression: true, DialContext: upPipe.dial}
		target, _ := url.Parse(upstream.URL)
		e, err := New(Config{Token: token, Upstream: target, Boots: h.boots, BootWait: 200 * time.Millisecond,
			Clock: h.clock, Transport: tr})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(upstream.Close)
		t.Cleanup(tr.CloseIdleConnections)
		t.Cleanup(e.FlushPasses)
		send := func(kid string) {
			req := httptest.NewRequest(http.MethodPost, authorizePath, strings.NewReader(authorizeBody))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(BootHeader, h.header(kid, http.MethodPost, authorizePath, []byte(authorizeBody)))
			e.ServeHTTP(httptest.NewRecorder(), req)
		}
		h.boots.fail = true
		send("boot-1")
		if got, _ := verdict.Load().(string); got != string(Unread) {
			t.Fatalf("boots away: %q", got)
		}
		h.boots.fail = false
		h.boots.slow = time.Second
		verdict.Store("none sent")
		started := time.Now()
		send("boot-5")
		if got, _ := verdict.Load().(string); got != string(Unread) || time.Since(started) != 200*time.Millisecond {
			t.Fatalf("a slow boot read: %q after %v", got, time.Since(started))
		}
	})
}

func TestABootIsReadOnceWithinItsTTLAndAMissForATenth(t *testing.T) {
	h := newHarness(t)
	for range 3 {
		h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
	}
	if h.boots.reads.Load() != 1 {
		t.Fatalf("reads within the TTL: %d", h.boots.reads.Load())
	}
	h.advance(10*time.Minute + time.Second)
	h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
	if h.boots.reads.Load() != 2 {
		t.Fatalf("reads past the TTL: %d", h.boots.reads.Load())
	}
	h.signed(t, "boot-9", http.MethodPost, authorizePath, authorizeBody, nil)
	h.signed(t, "boot-9", http.MethodPost, authorizePath, authorizeBody, nil)
	if h.boots.reads.Load() != 3 {
		t.Fatalf("a miss within a tenth: %d", h.boots.reads.Load())
	}
	h.advance(time.Minute + time.Second)
	h.signed(t, "boot-9", http.MethodPost, authorizePath, authorizeBody, nil)
	if h.boots.reads.Load() != 4 {
		t.Fatalf("a miss past a tenth: %d", h.boots.reads.Load())
	}
}

func TestABodyPastTheBoundIsPassedUnchecked(t *testing.T) {
	h := newHarness(t)
	body := strings.Repeat("x", maxBody+1)
	resp := h.send(t, http.MethodPost, "/internal/gateway/settle", body, map[string]string{TokenHeader: token, BootHeader: "kid=boot-1,sig=AA"})
	if resp.StatusCode != http.StatusPaymentRequired || h.last.verdict != string(Unchecked) || len(h.last.body) != len(body) {
		t.Fatalf("a large body: %d %q %d", resp.StatusCode, h.last.verdict, len(h.last.body))
	}
}

func TestPythonsCompressedAnswerPassesAsItsBytes(t *testing.T) {
	h := newHarness(t)
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set("Content-Length", "5")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("gzip!"))
	}
	resp := h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{TokenHeader: token})
	got, _ := io.ReadAll(resp.Body)
	if resp.Header.Get("Content-Encoding") != "gzip" || resp.Header.Get("Content-Length") != "5" || string(got) != "gzip!" {
		t.Fatalf("the bytes changed: %v %q", resp.Header, got)
	}
	if h.last.headers.Get("Accept-Encoding") != "" {
		t.Fatalf("the edge negotiated %q on the enclave's behalf", h.last.headers.Get("Accept-Encoding"))
	}
}

func TestAPythonThatIsNotReachedAnswersInItsEnvelope(t *testing.T) {
	h := newHarness(t)
	logs := &logLines{}
	h.edge.passes.logf, h.edge.passes.slow = logs.logf, -1
	h.upstream.Close()
	resp := h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{TokenHeader: token})
	var body struct {
		Error struct {
			Code    int    `json:"code"`
			Type    string `json:"type"`
			Message string `json:"message"`
			Source  string `json:"source"`
		} `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil || resp.StatusCode != http.StatusBadGateway ||
		body.Error.Code != 502 || body.Error.Type != "bad_gateway" || body.Error.Message == "" || body.Error.Source != "router" {
		t.Fatalf("python not reached: %d %+v %v", resp.StatusCode, body, err)
	}
	// A dial a real socket refuses is the pass's connect error.
	h.server.Close() // Waits for the request's handler, which times the pass.
	h.edge.FlushPasses()
	if lines := logs.with(slowPrefix); len(lines) != 1 || ms(t, fields(t, lines[0]), "connect_errors") < 1 {
		t.Fatalf("the refused dial's pass: %v", lines)
	}
}

// TestTheDigestIsPythons pins the digest layout to gateway_boot.py's
// boot_auth_digest: sha256(domain || METHOD || path || sha256(body)), with
// a vector computed by that function.
func TestTheDigestIsPythons(t *testing.T) {
	got := hex.EncodeToString(Digest("post", "/internal/gateway/authorize", []byte(`{"a":1}`)))
	if got != pythonVector {
		t.Fatalf("digest %s, want %s", got, pythonVector)
	}
}

func TestNewRefusesAMissingPartOrAnUpstreamPath(t *testing.T) {
	upstream, _ := url.Parse("http://python.internal")
	withPath, _ := url.Parse("http://python.internal/base")
	b := &boots{}
	for _, cfg := range []Config{
		{Upstream: upstream, Boots: b},
		{Token: token, Boots: b},
		{Token: token, Upstream: upstream},
		{Token: token, Upstream: withPath, Boots: b},
	} {
		if _, err := New(cfg); err == nil {
			t.Fatalf("accepted %+v", cfg)
		}
	}
}

func TestAQueryWithASemicolonReachesPythonAsItCame(t *testing.T) {
	h := newHarness(t)
	h.send(t, http.MethodPost, "/internal/gateway/settle-outbox/drain?limit=1;ignored=2", `{}`, map[string]string{TokenHeader: token})
	if h.last.query != "limit=1;ignored=2" {
		t.Fatalf("the query: %q", h.last.query)
	}
}

func TestABootHeaderNamedAsHopByHopIsAbsentForPython(t *testing.T) {
	h := newHarness(t)
	h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, map[string]string{"Connection": "close, " + BootHeader})
	if h.last.verdict != string(Absent) || h.last.headers.Get(BootHeader) != "" || h.boots.reads.Load() != 0 {
		t.Fatalf("a hop-by-hop boot header: verdict %q, python saw %q, reads %d", h.last.verdict, h.last.headers.Get(BootHeader), h.boots.reads.Load())
	}
}

func TestAPathBeyondPrintableASCIIIsUnchecked(t *testing.T) {
	h := newHarness(t)
	for _, path := range []string{"/internal/gateway/authorize%FF", "/internal/gateway/authorize%0A", "/internal/gateway/authoriz%C3%A9"} {
		header := h.header("boot-1", http.MethodPost, path, []byte(authorizeBody))
		h.send(t, http.MethodPost, path, authorizeBody, map[string]string{TokenHeader: token, BootHeader: header})
		if h.last.verdict != string(Unchecked) {
			t.Fatalf("%s: %q", path, h.last.verdict)
		}
	}
}

func TestTheHeaderIsStrippedAsPythonStripsLatin1(t *testing.T) {
	h := newHarness(t)
	good := h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody))
	// A no-break space byte (A0) and NEL (85) are whitespace to str.strip()
	// on a Latin-1 decoded header; the UTF-8 no-break space (C2 A0) is two
	// characters there, neither stripped as a pair.
	cases := map[string]Verdict{
		good + "\xa0":     Verified,
		"\x85" + good:     Verified,
		good + " \t":      Verified,
		good + "\xc2\xa0": Invalid,
		good + "\xff":     Invalid, // a byte that is a character to Python, not whitespace
		good + "\xa0\xff": Invalid,
	}
	for header, want := range cases {
		req, _ := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
		req.Header.Set(TokenHeader, token)
		req.Header[BootHeader] = []string{header}
		resp, err := plainClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if h.last.verdict != string(want) {
			t.Fatalf("%q: %q, want %q", header, h.last.verdict, want)
		}
	}
}

func TestAnOversizedBodyKeepsItsDeclaredLength(t *testing.T) {
	h := newHarness(t)
	body := strings.Repeat("x", maxBody+1)
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/internal/gateway/settle", strings.NewReader(body))
	req.Header.Set(TokenHeader, token)
	req.Header.Set(BootHeader, "kid=boot-1,sig=AA")
	req.ContentLength = int64(len(body))
	resp, err := plainClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if h.last.headers.Get("Content-Length") != fmt.Sprint(len(body)) || len(h.last.body) != len(body) || h.last.verdict != string(Unchecked) {
		t.Fatalf("an oversized body: length %q, got %d, verdict %q", h.last.headers.Get("Content-Length"), len(h.last.body), h.last.verdict)
	}
}

func TestAConnectionTokenIsTrimmedAsTheProxyTrimsIt(t *testing.T) {
	// The proxy trims ASCII whitespace from Connection's tokens; a no-break
	// space is not that, so the boot header stays and the verdict is its.
	h := newHarness(t)
	h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, map[string]string{"Connection": "\xc2\xa0" + BootHeader + "\xc2\xa0"})
	if h.last.verdict != string(Verified) || h.last.headers.Get(BootHeader) == "" {
		t.Fatalf("a token the proxy keeps: verdict %q, python saw %q", h.last.verdict, h.last.headers.Get(BootHeader))
	}
}

func TestARedirectPythonBuildsNamesTheCallersAuthority(t *testing.T) {
	h := newHarness(t)
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Location", h.upstream.URL+"/internal/gateway/authorize")
		w.WriteHeader(http.StatusTemporaryRedirect)
	}
	client := &http.Client{Transport: plainClient.Transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	for _, c := range []struct{ proto, want string }{{"", "http://edge.example/internal/gateway/authorize"}, {"https", "https://edge.example/internal/gateway/authorize"}} {
		req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/internal/gateway/authorize/", strings.NewReader(authorizeBody))
		req.Host = "edge.example"
		req.Header.Set(TokenHeader, token)
		if c.proto != "" {
			req.Header.Set("X-Forwarded-Proto", c.proto)
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusTemporaryRedirect || resp.Header.Get("Location") != c.want {
			t.Fatalf("a redirect: %d %q, want %q", resp.StatusCode, resp.Header.Get("Location"), c.want)
		}
	}
	// A redirect elsewhere is not touched.
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Location", "https://elsewhere.example/x")
		w.WriteHeader(http.StatusFound)
	}
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
	req.Header.Set(TokenHeader, token)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.Header.Get("Location") != "https://elsewhere.example/x" {
		t.Fatalf("elsewhere: %q", resp.Header.Get("Location"))
	}
}

func TestABearerTokenIsStrippedAsPythonStripsIt(t *testing.T) {
	h := newHarness(t)
	boot := h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody))
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+authorizePath, strings.NewReader(authorizeBody))
	req.Header["Authorization"] = []string{"Bearer \xa0" + token + "\xa0"}
	req.Header.Set(BootHeader, boot)
	resp, err := plainClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if h.last.verdict != string(Verified) {
		t.Fatalf("a bearer token with Latin-1 spaces: %q", h.last.verdict)
	}
}

func TestTheBootCacheIsBounded(t *testing.T) {
	h := newHarness(t)
	for i := range maxCachedBoots + 10 {
		h.signed(t, fmt.Sprintf("boot-x%d", i), http.MethodPost, authorizePath, authorizeBody, nil)
	}
	h.edge.mu.Lock()
	size := len(h.edge.boots)
	h.edge.mu.Unlock()
	if size > maxCachedBoots {
		t.Fatalf("the cache grew to %d", size)
	}
	// Once the misses expire, the next read sweeps them.
	h.advance(2 * time.Minute)
	h.signed(t, "boot-1", http.MethodPost, authorizePath, authorizeBody, nil)
	h.edge.mu.Lock()
	size = len(h.edge.boots)
	h.edge.mu.Unlock()
	if size != 1 {
		t.Fatalf("after the sweep: %d entries", size)
	}
}

func TestTheTokenIsReadFromTheHeadersPythonWillSee(t *testing.T) {
	h := newHarness(t)
	boot := h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody))
	// A wrong bearer token the request drops as hop-by-hop is not Python's
	// credential; the header token is, and the signature is checked.
	h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{
		"Authorization": "Bearer wrong", "Connection": "Authorization", TokenHeader: token, BootHeader: boot,
	})
	if h.last.verdict != string(Verified) || h.last.headers.Get("Authorization") != "" {
		t.Fatalf("a dropped bearer: verdict %q, python saw %q", h.last.verdict, h.last.headers.Get("Authorization"))
	}
	// And a right token the request drops is no credential at all.
	h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{
		"Connection": TokenHeader, TokenHeader: token, BootHeader: boot,
	})
	if h.last.verdict != "" || h.last.headers.Get(TokenHeader) != "" {
		t.Fatalf("a dropped token: verdict %q, python saw %q", h.last.verdict, h.last.headers.Get(TokenHeader))
	}
}

func TestHeaderNamesAndSchemesFoldOverASCIIAlone(t *testing.T) {
	h := newHarness(t)
	boot := h.header("boot-1", http.MethodPost, authorizePath, []byte(authorizeBody))
	// A Connection token with a long s is not the token header's name: the
	// proxy keeps the header, Python reads it, and so does the edge.
	h.send(t, http.MethodPost, authorizePath, authorizeBody, map[string]string{
		"Connection": "X-Tru\u017ftedrouter-Internal-Token", TokenHeader: token, BootHeader: boot,
	})
	if h.last.verdict != string(Verified) || h.last.headers.Get(TokenHeader) != token {
		t.Fatalf("a folded name: verdict %q, python saw %q", h.last.verdict, h.last.headers.Get(TokenHeader))
	}
	// And `httpſ` is not https.
	h.respond = func(w http.ResponseWriter) {
		w.Header().Set("Location", h.upstream.URL+"/internal/gateway/authorize")
		w.WriteHeader(http.StatusTemporaryRedirect)
	}
	client := &http.Client{Transport: plainClient.Transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/internal/gateway/authorize/", strings.NewReader(authorizeBody))
	req.Host = "edge.example"
	req.Header.Set(TokenHeader, token)
	req.Header.Set("X-Forwarded-Proto", "http\u017f")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.Header.Get("Location") != "http://edge.example/internal/gateway/authorize" {
		t.Fatalf("a folded scheme: %q", resp.Header.Get("Location"))
	}
}

func TestACallerWithNoHostIsRefusedInPythonsEnvelope(t *testing.T) {
	h := newHarness(t)
	conn, err := net.Dial("tcp", strings.TrimPrefix(h.server.URL, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_, _ = fmt.Fprintf(conn, "POST /internal/gateway/authorize/ HTTP/1.0\r\n%s: %s\r\nContent-Length: 0\r\n\r\n", TokenHeader, token)
	raw, _ := io.ReadAll(conn)
	if !strings.HasPrefix(string(raw), "HTTP/1.0 400") || !strings.Contains(string(raw), `"type":"bad_request"`) || h.last != nil {
		t.Fatalf("a hostless caller:\n%s\npassed: %v", raw, h.last != nil)
	}
}

func TestAnAbsoluteFormTargetWithNoPathIsTheRoot(t *testing.T) {
	h := newHarness(t)
	header := h.header("boot-1", http.MethodPost, "/", []byte(authorizeBody))
	conn, err := net.Dial("tcp", strings.TrimPrefix(h.server.URL, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_, _ = fmt.Fprintf(conn, "POST http://edge.example HTTP/1.1\r\nHost: edge.example\r\n%s: %s\r\n%s: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s",
		TokenHeader, token, BootHeader, header, len(authorizeBody), authorizeBody)
	raw, _ := io.ReadAll(conn)
	if !strings.HasPrefix(string(raw), "HTTP/1.1 402") || h.last == nil || h.last.verdict != string(Verified) || h.last.path != "/" {
		t.Fatalf("an absolute-form target:\n%s\nlast %+v", raw, h.last)
	}
}

// lateEnd is a request body whose read past its declared length, the
// transport's look for the end, waits until let: the scheduling that leaves
// that read until after the answer's first bytes reached the caller. What
// the read found goes to found.
type lateEnd struct {
	io.ReadCloser
	left  int64
	let   <-chan struct{}
	found chan<- error
}

func (b *lateEnd) Read(p []byte) (int, error) {
	if b.left > 0 {
		n, err := b.ReadCloser.Read(p)
		b.left -= int64(n)
		return n, err
	}
	<-b.let
	n, err := b.ReadCloser.Read(p)
	select {
	case b.found <- err:
	default:
	}
	return n, err
}

// lateTransport sends each request with its body a lateEnd.
type lateTransport struct {
	base  http.RoundTripper
	let   <-chan struct{}
	found chan<- error
}

func (l lateTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Body == nil {
		return l.base.RoundTrip(r)
	}
	out := r.Clone(r.Context())
	out.Body = &lateEnd{ReadCloser: r.Body, left: r.ContentLength, let: l.let, found: l.found}
	return l.base.RoundTrip(out)
}

// TestTheBodyIsTheProxysWhileTheAnswerStreams: the transport, having sent
// the declared length, reads the body once more to find its end, and that
// read can come after Python's first bytes reached the caller. It finds the
// end, and the answer streams on to its trailer, on each path that passes
// the body as it came: the server's close of its body as the answer's
// headers go out failed that read, and had the transport close the
// connection the answer was streaming on.
func TestTheBodyIsTheProxysWhileTheAnswerStreams(t *testing.T) {
	for _, c := range []struct {
		name    string
		headers map[string]string
		body    string
	}{
		{"with the token, unsigned", map[string]string{TokenHeader: token}, authorizeBody},
		{"without the token", map[string]string{}, authorizeBody},
		{"past the bound", map[string]string{TokenHeader: token, BootHeader: "kid=boot-1,sig=AA"},
			strings.Repeat("x", maxBody+1)},
	} {
		t.Run(c.name, func(t *testing.T) {
			let, release, found := make(chan struct{}), make(chan struct{}), make(chan error, 1)
			open := func(c chan struct{}) {
				select {
				case <-c:
				default:
					close(c)
				}
			}
			var got atomic.Int64
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n, _ := io.Copy(io.Discard, r.Body)
				got.Store(n)
				w.Header().Set("Trailer", "X-Python-Trailer")
				w.WriteHeader(http.StatusOK)
				_, _ = io.WriteString(w, `{"data":`)
				w.(http.Flusher).Flush()
				<-release
				_, _ = io.WriteString(w, `{}}`)
				w.Header().Set("X-Python-Trailer", "done")
			}))
			t.Cleanup(upstream.Close)
			target, _ := url.Parse(upstream.URL)
			e, err := New(Config{Token: token, Upstream: target, Boots: &boots{by: map[string]Boot{}},
				Transport: lateTransport{base: &http.Transport{DisableCompression: true}, let: let, found: found}})
			if err != nil {
				t.Fatal(err)
			}
			server := httptest.NewServer(e)
			t.Cleanup(server.Close)
			t.Cleanup(func() { open(let); open(release) })
			req, err := http.NewRequest(http.MethodPost, server.URL+authorizePath, strings.NewReader(c.body))
			if err != nil {
				t.Fatal(err)
			}
			for k, v := range c.headers {
				req.Header.Set(k, v)
			}
			resp, err := plainClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			first := make([]byte, len(`{"data":`))
			if _, err := io.ReadFull(resp.Body, first); err != nil || string(first) != `{"data":` {
				t.Fatalf("the first bytes: %q %v", first, err)
			}
			if got.Load() != int64(len(c.body)) {
				t.Fatalf("Python read %d bytes of %d", got.Load(), len(c.body))
			}
			open(let)
			select {
			case err := <-found:
				if err != io.EOF {
					t.Fatalf("the read for the body's end found %v, not the end", err)
				}
			case <-time.After(time.Minute):
				t.Fatal("the transport did not read for the body's end")
			}
			open(release)
			rest, err := io.ReadAll(resp.Body)
			if err != nil || string(rest) != `{}}` || resp.Trailer.Get("X-Python-Trailer") != "done" {
				t.Fatalf("the rest %q %v, trailer %v", rest, err, resp.Trailer)
			}
		})
	}
}

// TestABodyThatFailsToReadClosesTheConnection: a chunked body with a
// malformed chunk is answered, and the connection closes after the answer;
// the bytes after the bad chunk are never read as a request of their own,
// so a request pipelined behind it reaches neither Python nor the caller.
func TestABodyThatFailsToReadClosesTheConnection(t *testing.T) {
	for name, headers := range map[string]string{
		"with the token, unsigned": TokenHeader + ": " + token + "\r\n",
		"without the token":        "",
		"with the token, signed":   TokenHeader + ": " + token + "\r\n" + BootHeader + ": kid=boot-1,sig=AA\r\n",
	} {
		t.Run(name, func(t *testing.T) {
			var mu sync.Mutex
			var paths []string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				paths = append(paths, r.URL.Path)
				mu.Unlock()
				_, _ = io.Copy(io.Discard, r.Body)
				_, _ = io.WriteString(w, "ok "+r.URL.Path)
			}))
			t.Cleanup(upstream.Close)
			target, _ := url.Parse(upstream.URL)
			e, err := New(Config{Token: token, Upstream: target, Boots: &boots{by: map[string]Boot{}}})
			if err != nil {
				t.Fatal(err)
			}
			server := httptest.NewServer(e)
			t.Cleanup(server.Close)
			conn, err := net.Dial("tcp", server.Listener.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			_, _ = io.WriteString(conn, "POST "+authorizePath+" HTTP/1.1\r\nHost: edge.example\r\n"+headers+
				"Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\nzz\r\n"+
				"GET /pipelined HTTP/1.1\r\nHost: edge.example\r\n\r\n")
			_ = conn.SetReadDeadline(time.Now().Add(time.Minute))
			read := bufio.NewReader(conn)
			var answers []string
			for {
				resp, err := http.ReadResponse(read, nil)
				if errors.Is(err, os.ErrDeadlineExceeded) {
					t.Fatalf("the connection was left open after %v", answers)
				}
				if err != nil {
					break
				}
				body, _ := io.ReadAll(resp.Body)
				answers = append(answers, fmt.Sprintf("%d %q", resp.StatusCode, body))
			}
			mu.Lock()
			defer mu.Unlock()
			if len(answers) != 1 || slices.Contains(paths, "/pipelined") {
				t.Fatalf("answers %v, Python saw %v", answers, paths)
			}
		})
	}
}
