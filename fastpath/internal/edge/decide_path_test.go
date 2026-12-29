package edge

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	gotoken "go/token"
	"go/types"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The decide path (decide_path.go) over the P1 goldens and against each of
// its rules: the case's request through the edge with -edge-decide on, a
// fake front door answering the case's admission, a fake store answering
// the case's insert outcome, and a fake Python that counts what reaches it.

// fakeAdmitter is the node's front door: authorize answers each admit (the
// case's envelope by default), and every admit and refund is kept.
type fakeAdmitter struct {
	authorize func(ctx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized
	mu        sync.Mutex
	asked     []frontdoor.AuthorizeOf
	refunds   []frontdoor.RefundOf
	// refundLive is whether each refund was sent on a context no one had
	// cancelled, with a deadline at most RefundBudget away. One whose
	// deadline passed before it got here is live too: a slow machine's.
	refundLive []bool
	// off are the workspaces its switch copy does not enable (Enabled);
	// every other is enabled.
	off map[string]bool
}

func (f *fakeAdmitter) Enabled(workspace string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return !f.off[workspace]
}

func (f *fakeAdmitter) Authorize(ctx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized {
	f.mu.Lock()
	f.asked = append(f.asked, a)
	f.mu.Unlock()
	return f.authorize(ctx, a)
}

func (f *fakeAdmitter) Refund(ctx context.Context, r frontdoor.RefundOf) frontdoor.TerminalAnswer {
	d, ok := ctx.Deadline()
	f.mu.Lock()
	f.refunds = append(f.refunds, r)
	f.refundLive = append(f.refundLive, !errors.Is(ctx.Err(), context.Canceled) && ok && time.Until(d) <= RefundBudget)
	f.mu.Unlock()
	return frontdoor.TerminalAnswer{Status: frontdoor.Won}
}

func (f *fakeAdmitter) SettleByOwner(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
	return frontdoor.TerminalAnswer{Status: frontdoor.Failed}, ""
}

func (f *fakeAdmitter) Heartbeat(context.Context, frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
	return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
}

func (f *fakeAdmitter) Disposition(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
	return frontdoor.DispositionAnswer{Status: frontdoor.Pending}
}

func (f *fakeAdmitter) seen() ([]frontdoor.AuthorizeOf, []frontdoor.RefundOf, []bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.asked), slices.Clone(f.refunds), slices.Clone(f.refundLive)
}

// fakeInserter is the store's insert: insert answers each, with code as
// the transaction's error's, and the rows of each are kept.
type fakeInserter struct {
	insert func(ctx context.Context) store.InsertOutcome
	code   codes.Code
	mu     sync.Mutex
	rows   []gwauth.Composed
}

func (f *fakeInserter) InsertLeasedAuthorization(ctx context.Context, a gwauth.AuthorizationRow,
	r gwauth.ReservationRow) (store.InsertOutcome, codes.Code) {
	f.mu.Lock()
	f.rows = append(f.rows, gwauth.Composed{Authorization: a, Reservation: r})
	f.mu.Unlock()
	return f.insert(ctx), f.code
}

func (f *fakeInserter) inserted() []gwauth.Composed {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.rows)
}

// decideEdge is an edge with the decide path on over one case's world, its
// snapshot and policy held, its decide copy on for the case's workspace, the
// fake front door bound and a fake Python answering 418 to whatever passes.
type decideEdge struct {
	edge     *Edge
	python   *fakePython
	cache    *recordingCache
	admitter *fakeAdmitter
	rows     *fakeInserter
	holder   *LateAdmitter
	policy   *routingsnapshot.EdgePolicy
	logs     *logLines
}

func newDecideEdge(t *testing.T, f authorizeFile, c authorizeCase, py *fakePython) *decideEdge {
	t.Helper()
	return newDecideEdgeWith(t, f, c, py, nil)
}

func pipeEdgeServer(t *testing.T, handler http.Handler) (*httptest.Server, *http.Client) {
	t.Helper()
	server, pl := newPipeServer(10041, false, nil, handler)
	client := &http.Client{Transport: &http.Transport{DisableCompression: true, DialContext: pl.dial}}
	t.Cleanup(server.Close)
	t.Cleanup(client.CloseIdleConnections)
	return server, client
}

// newDecideEdgeWith is newDecideEdge with the full shadow on too when
// shadow is not nil, as production runs both (-edge-decide and
// -edge-decide-shadow): the shadow follows what the decide path passes.
func newDecideEdgeWith(t *testing.T, f authorizeFile, c authorizeCase, py *fakePython,
	shadow *DecideShadowConfig) *decideEdge {
	t.Helper()
	requireBubble(t)
	if py == nil {
		py = newFakePython(t)
	}
	py.respond.Store(func() *func(http.ResponseWriter) {
		f := answerWith(http.StatusTeapot, []byte(`{"python":true}`))
		return &f
	}())
	eol := endOfLifeOf(t, c)
	h := &decideEdge{python: py, holder: &LateAdmitter{}, logs: &logLines{},
		admitter: &fakeAdmitter{authorize: func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
			return frontdoor.Authorized{Status: frontdoor.Admitted, Envelope: c.Admitted.Envelope, EndOfLife: eol,
				Lease: "test-lease-0123456789a"}
		}},
		rows: &fakeInserter{insert: func(context.Context) store.InsertOutcome { return store.Inserted }}}
	upstream, _ := url.Parse(py.server.URL)
	snapshotURL, _ := url.Parse(py.server.URL + "/internal/fastpath/routing-snapshot")
	policyURL, _ := url.Parse(py.server.URL + "/internal/fastpath/edge-policy")
	public, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	keys := []SnapshotKey{{Kid: "routing-snapshot-1", PublicKey: public}}
	h.policy = policyOf(t, f, c)
	h.cache = &recordingCache{KeyCache: warmCache(t, &fakeWorld{c: c}, lookupHashOf(c.body()), c.at())}
	e, err := New(Config{Token: f.InternalToken, Upstream: upstream, Boots: bootsOf(t, f, c),
		Clock: func() time.Time { return c.at() }, Logf: h.logs.logf, Transport: py.transport,
		Snapshot: SnapshotConfig{URL: snapshotURL, Keys: keys, Plane: "gcp/us-central1"},
		Policy:   PolicyConfig{URL: policyURL, Keys: keys, Plane: "gcp/us-central1"},
		Admitter: h.holder,
		Decide:   &DecideConfig{Cache: h.cache, Decides: &fakeDecides{}, Rows: h.rows, Mint: pinnedMint(c)},
		DecideShadow: func() *DecideShadowConfig {
			if shadow != nil && shadow.Cache == nil {
				shadow.Cache = h.cache
			}
			return shadow
		}()})
	if err != nil {
		t.Fatal(err)
	}
	snap := snapshotOver(t, f, h.policy)
	e.poller.current.Store(hold(snap, routingsnapshot.Claims{CompiledAt: snap.CompiledAt, NotAfter: snap.NotAfter,
		SHA256: "golden-snapshot"}))
	e.policy.current.Store(&heldPolicy{policy: h.policy, claims: routingsnapshot.PolicyClaims{IssuedAt: h.policy.IssuedAt,
		NotAfter: h.policy.NotAfter, SHA256: "golden-policy"}})
	view := decideAll(h.policy, c.Facts.Key.WorkspaceID, c.at())
	e.decider.decides.current.Store(&view)
	t.Cleanup(e.FlushPasses)
	if e.full != nil {
		e.full.decides.current.Store(&view)
		t.Cleanup(e.WaitDecideShadow)
	}
	h.holder.Bind(h.admitter)
	h.edge = e
	t.Cleanup(e.WaitDecide)
	return h
}

// request is the case's request as the enclave sends it, on ctx.
func request(c authorizeCase, ctx context.Context) *http.Request {
	req := httptest.NewRequest(http.MethodPost, c.Request.Path, bytes.NewReader(c.body())).WithContext(ctx)
	req.Header = c.header()
	return req
}

// send is the case's request through the edge, and the edge's answer once
// its refunds are sent and its pass mix counted.
func (h *decideEdge) send(t *testing.T, c authorizeCase) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	h.edge.ServeHTTP(rec, request(c, context.Background()))
	h.edge.decider.refunds.Wait()
	h.edge.decider.mixPending.Wait()
	h.edge.decider.choices.pending.Wait()
	return rec
}

// goTiming is §6's timing object as Go writes it, any values.
var goTiming = regexp.MustCompile(`"timing":\{"total_ms":\d+,"spanner_rpcs":\d+,"key_lookup_ms":\d+,"routing_ms":\d+,` +
	`"store_ms":\d+,"post_commit_ms":\d+\}`)

// withGoldenTiming is body with Go's timing values replaced by the
// goldens' zeros: the keys and their order must be §6's, and the values are
// diagnostics (the comparator ignores them).
func withGoldenTiming(body []byte) string {
	return goTiming.ReplaceAllString(string(body),
		`"timing":{"total_ms":0,"spanner_rpcs":0,"key_lookup_ms":0,"routing_ms":0,"store_ms":0,"post_commit_ms":0}`)
}

// ownerAnswers are the front door's answers the goldens' owner.* passes
// stand for.
var ownerAnswers = map[string]frontdoor.Status{
	PassOwnerOff: frontdoor.Off, PassOwnerBusy: frontdoor.Busy, PassOwnerInvalid: frontdoor.Invalid,
	PassOwnerFailed: frontdoor.Failed,
}

// insertFaults are the goldens' leased inserts (§10.1's insert), each as
// the commit's error, how many times its callback ran, and whether the row
// is there for the read-back: what the store's insert meets.
var insertFaults = map[string]struct {
	code   codes.Code // codes.OK: committed
	runs   int32
	landed bool
}{
	"inserted":            {codes.OK, 1, true},
	"unknown_landed":      {codes.DeadlineExceeded, 1, true},
	"unknown_not_landed":  {codes.DeadlineExceeded, 1, false},
	"invalid_argument":    {codes.InvalidArgument, 1, false},
	"failed_precondition": {codes.FailedPrecondition, 1, false},
	"aborted":             {codes.Aborted, 2, false},
}

// insertOf is the store's outcome for a case: its insert's error
// classified by store.ClassifyInsert (so a golden label cannot drift from
// §8.4's table), then the store's one read-back. A case Python found the
// scope taken for is AlreadyExists with no row of ours. With it, the code
// the store reports.
func insertOf(t *testing.T, c authorizeCase) (store.InsertOutcome, codes.Code) {
	t.Helper()
	fault, ok := insertFaults[c.Insert]
	if !ok {
		t.Fatalf("%s: insert %q", c.Name, c.Insert)
	}
	if c.Expect.Reason == PassInsertScopeTaken {
		fault.code, fault.landed = codes.AlreadyExists, false
	}
	var err error
	if fault.code != codes.OK {
		err = status.Error(fault.code, c.Insert)
	}
	outcome, alreadyExists := store.ClassifyInsert(err, fault.runs)
	switch {
	case outcome != store.Unknown:
		return outcome, fault.code
	case fault.landed:
		return store.Landed, fault.code
	case alreadyExists:
		return store.ScopeTaken, fault.code
	}
	return store.Unknown, fault.code
}

// bodyStreams is whether a case's body asks for a stream (body.stream true).
func bodyStreams(t *testing.T, body []byte) bool {
	t.Helper()
	var b struct {
		Stream *bool `json:"stream"`
	}
	if err := json.Unmarshal(body, &b); err != nil {
		t.Fatalf("case body: %v", err)
	}
	return b.Stream != nil && *b.Stream
}

// TestEveryGoldenCaseThroughTheDecidePath: with the decide path on, every
// answered case is answered by the edge with Python's 200 byte for byte
// (timing values aside), Python never reached, its rows inserted as Python
// wrote them, and nothing refunded (a request naming a cache_affinity_key
// among them, in Python's cold order, §1 item 5); the unavailable case is Python's 503
// exactly, Retry-After 1, the hold kept, counted by its insert's code; every
// pass case reaches Python
// with its §3 reason counted, the owner asked only for a reason after the
// admit, and a refund sent for exactly the insert's passes (its own
// envelope, Python's refund money, on a live context of its own).
func TestEveryGoldenCaseThroughTheDecidePath(t *testing.T) {
	f := authorizeGoldens(t)
	answered, unavailable, passed, refunded, affinity, streams, ceilings := 0, 0, 0, 0, 0, 0, 0
	unavailableCodes := map[string]int{}
	bubble.Test(t, func(t *testing.T) {
		py := newFakePython(t)
		for _, c := range f.Cases {
			h := newDecideEdge(t, f, c, py)
			reason := c.Expect.Reason
			switch {
			case reason == PassOwnerUnreachable:
				h.holder.Bind(nil)
			case ownerAnswers[reason] != "":
				status := ownerAnswers[reason]
				h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: status}
				}
			}
			outcome, code := insertOf(t, c)
			h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return outcome }, code
			hits := py.hits.Load()
			rec := h.send(t, c)
			reached := py.hits.Load() - hits
			asked, refunds, live := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if got := strings.Count(h.logs.all(), "gateway.provider_choice "); got != int(counts.Answered) {
				t.Errorf("%s: %d provider-choice observations for %d edge answers", c.Name, got, counts.Answered)
			}
			_, evaluatorPassed := evaluatorPasses[c.Name]
			switch {
			case c.Expect.Outcome == "answer" && !evaluatorPassed:
				if rec.Code != http.StatusOK || withGoldenTiming(rec.Body.Bytes()) != c.Expect.Response || reached != 0 {
					t.Errorf("%s: %d %s (Python reached %d)\nwant %s", c.Name, rec.Code, rec.Body.Bytes(), reached,
						c.Expect.Response)
					continue
				}
				if rec.Header().Get("Content-Type") != "application/json" ||
					rec.Header().Get("Content-Length") != strconv.Itoa(rec.Body.Len()) || rec.Header().Get("Content-Encoding") != "" {
					t.Errorf("%s: headers %v", c.Name, rec.Header())
				}
				rows := h.rows.inserted()
				if len(rows) != 1 || !rowsAreGoldens(t, c, rows[0]) {
					t.Errorf("%s: %d inserts", c.Name, len(rows))
				}
				// The lease is asked for the reservation, not the rows' estimate,
				// for a stream's hold as a stream (except step 15 messages streams,
				// which are admitted with Stream false and Ceiling 0), and with the
				// Ceiling Python's pilot sent (none but a stream's estimate above
				// its hold, with the policy's fastpath_stream_ceiling).
				wantStream := bodyStreams(t, c.body())
				if payload, ok := c.Expect.AuthorizationRow["payload"].(string); ok &&
					strings.Contains(payload, `"stage_d_reason":"`+gwauth.StageDLeasedMessages+`"`) {
					wantStream = false
				}
				want := frontdoor.AuthorizeOf{Workspace: c.Facts.Key.WorkspaceID, Request: c.IDs.AuthorizationID,
					Estimate: c.Expect.Reservation, Stream: wantStream, Boot: []byte(c.Boot.Kid),
					Ceiling: c.Expect.Ceiling, Admission: c.Expect.Admission}
				if len(asked) != 1 || asked[0].Workspace != want.Workspace || asked[0].Request != want.Request ||
					asked[0].Estimate != want.Estimate || string(asked[0].Boot) != string(want.Boot) ||
					asked[0].Stream != want.Stream || asked[0].Ceiling != want.Ceiling ||
					asked[0].Admission != want.Admission ||
					asked[0].OpenHeartbeat {
					t.Errorf("%s: the admit %+v, want %+v", c.Name, asked, want)
				}
				if want.Stream {
					streams++
				}
				if want.Ceiling != 0 {
					if want.Ceiling != c.Expect.Estimate || want.Ceiling <= want.Estimate || !want.Stream {
						t.Errorf("%s: a ceiling of %d for a hold of %d, estimate %d (stream %v)", c.Name, want.Ceiling,
							want.Estimate, c.Expect.Estimate, want.Stream)
					}
					ceilings++
				}
				if len(refunds) != 0 || counts.Answered != 1 || (counts.ReadBack == 1) != (outcome == store.Landed) {
					t.Errorf("%s: refunds %d, counts %+v", c.Name, len(refunds), counts)
				}
				if c.Expect.Affinity != nil {
					affinity++
				}
				answered++
			case c.Expect.Outcome == "unavailable":
				if rec.Code != http.StatusServiceUnavailable || withGoldenTiming(rec.Body.Bytes()) != c.Expect.Response ||
					rec.Header().Get("Retry-After") != "1" || rec.Header().Get("Content-Type") != "application/json" ||
					reached != 0 || len(refunds) != 0 || counts.Unavailable != 1 {
					t.Errorf("%s: %d %v %s, refunds %d, Python reached %d", c.Name, rec.Code, rec.Header(), rec.Body.Bytes(),
						len(refunds), reached)
				}
				if !maps.Equal(counts.UnavailableByCode, map[string]int64{codeName(code): 1}) {
					t.Errorf("%s: unavailable by code %v, want %s", c.Name, counts.UnavailableByCode, codeName(code))
				}
				unavailableCodes[codeName(code)]++
				unavailable++
			default:
				if evaluatorPassed {
					reason = PassEvaluate
				}
				want := reason
				if reason == PassEvaluateRefused && counts.Passed[PassEvaluate] == 1 {
					// A refusal Go's evaluator does not reproduce passes as
					// evaluate.pass (TestEveryGoldenCaseThroughThePipeline).
					want = PassEvaluate
				}
				if rec.Code != http.StatusTeapot || reached != 1 || counts.Passed[want] != 1 || counts.Answered != 0 {
					t.Errorf("%s: %d, Python reached %d, counts %+v; want a pass for %s", c.Name, rec.Code, reached, counts,
						want)
					continue
				}
				admits := strings.HasPrefix(reason, "owner.") && reason != PassOwnerUnreachable ||
					strings.HasPrefix(reason, "insert.")
				if (len(asked) == 1) != admits || len(asked) > 1 {
					t.Errorf("%s: asked the owner %d times", c.Name, len(asked))
				}
				if strings.HasPrefix(reason, "insert.") {
					if len(refunds) != 1 || refunds[0].Envelope != c.Admitted.Envelope ||
						string(refunds[0].Money) != fmt.Sprintf(`{"boot":%q,"charge":0,"estimate":0}`,
							base64.StdEncoding.EncodeToString([]byte(c.Boot.Kid))) || !live[0] || counts.Refunded != 1 {
						t.Errorf("%s: refunds %+v (live %v)", c.Name, refunds, live)
					}
					refunded++
				} else if len(refunds) != 0 {
					t.Errorf("%s: %d refunds of a pass with no hold", c.Name, len(refunds))
				}
				passed++
			}
			if n := h.edge.decider.inflight.inFlight(lookupHashOf(c.body())); n != 0 {
				t.Errorf("%s: %d still in flight", c.Name, n)
			}
		}
	})
	t.Logf("%d answered (%d naming a cache_affinity_key), %d unavailable, %d passed (%d refunded)", answered, affinity,
		unavailable, passed, refunded)
	// The streams' (the edge policy carrying fastpath_edge_streams): 28
	// answered, one unavailable, one refunded; the two past the hold bound
	// pass as stream.hold. With fastpath_stream_ceiling (streams section
	// 12.4, PR 4) the same two are answered with their ceilings, and one at
	// the bound and one request that does not stream with none. The settle
	// marks' nine are answered, eight of them streams, the step-12 heartbeat
	// marks' eleven are answered, ten of them streams, the step-17
	// non-streaming marks' eleven are answered, none of them streams, and the
	// step-15 messages marks' fourteen are answered, none of them admitted as
	// streams.
	if answered != 203+31+9+11+11+14 || streams != 31+8+10 || ceilings != 2 || affinity != 18 || unavailable != 3+1 || refunded != 7+1 {
		t.Fatalf("answered %d (%d streams, %d with a ceiling, %d with a cache affinity key), unavailable %d, refunded %d: "+
			"not the goldens' counts", answered, streams, ceilings, affinity, unavailable, refunded)
	}
	// The goldens' three unavailable answers, a code each: the clock ahead
	// of Spanner's among them (§8.4).
	if !maps.Equal(unavailableCodes, map[string]int{"deadline_exceeded": 1 + 1, "failed_precondition": 1, "aborted": 1}) {
		t.Fatalf("the unavailable answers' codes: %v", unavailableCodes)
	}
}

// baseDecide is an edge over the plain answered case.
func baseDecide(t *testing.T) (*decideEdge, authorizeCase) {
	t.Helper()
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	return newDecideEdge(t, f, c, nil), c
}

// TestOnlyARowOfOursIsAnswered: of each insert outcome, Inserted and Landed
// answer 200 (Landed as after a read-back), Unknown answers Python's 503
// and keeps the hold, and ScopeTaken and Failed refund and pass. An admit
// with no envelope passes, with nothing to refund with.
func TestOnlyARowOfOursIsAnswered(t *testing.T) {
	for _, tc := range []struct {
		outcome  store.InsertOutcome
		status   int
		refunds  int
		toPython bool
		wantRPCs string
	}{
		{store.Inserted, http.StatusOK, 0, false, `"spanner_rpcs":2,`},
		{store.Landed, http.StatusOK, 0, false, `"spanner_rpcs":3,`},
		{store.Unknown, http.StatusServiceUnavailable, 0, false, `"spanner_rpcs":3,`},
		{store.ScopeTaken, http.StatusTeapot, 1, true, ""},
		{store.Failed, http.StatusTeapot, 1, true, ""},
	} {
		t.Run(tc.outcome.String(), func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, c := baseDecide(t)
				h.rows.insert = func(context.Context) store.InsertOutcome { return tc.outcome }
				rec := h.send(t, c)
				_, refunds, _ := h.admitter.seen()
				if rec.Code != tc.status || len(refunds) != tc.refunds || (h.python.hits.Load() == 1) != tc.toPython {
					t.Errorf("%v: %d, %d refunds, Python reached %d", tc.outcome, rec.Code, len(refunds), h.python.hits.Load())
				}
				if tc.wantRPCs != "" && !bytes.Contains(rec.Body.Bytes(), []byte(tc.wantRPCs)) {
					t.Errorf("%v: want %s in %s", tc.outcome, tc.wantRPCs, rec.Body.Bytes())
				}
				if tc.outcome == store.Unknown && !bytes.HasPrefix(rec.Body.Bytes(),
					[]byte(`{"error":{"code":503,"message":"Authorization unavailable; retry","type":"service_unavailable",`)) {
					t.Errorf("unknown: %s", rec.Body.Bytes())
				}
			})
		})
	}
	t.Run("no_envelope", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, c := baseDecide(t)
			h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
				return frontdoor.Authorized{Status: frontdoor.Admitted, EndOfLife: c.at()}
			}
			rec := h.send(t, c)
			_, refunds, _ := h.admitter.seen()
			if rec.Code != http.StatusTeapot || len(refunds) != 0 || len(h.rows.inserted()) != 0 ||
				h.edge.DecideCounts().Passed[PassOwnerInvalid] != 1 {
				t.Errorf("admitted with no envelope: %d, %d refunds, %d inserts", rec.Code, len(refunds), len(h.rows.inserted()))
			}
		})
	})
}

// refundContexts is a front door that keeps what was left of each refund's
// context when it was sent.
type refundContexts struct {
	*fakeAdmitter
	left []time.Duration
	errs []error
}

func (f *refundContexts) Refund(ctx context.Context, r frontdoor.RefundOf) frontdoor.TerminalAnswer {
	var left time.Duration
	if at, bounded := ctx.Deadline(); bounded {
		left = time.Until(at)
	}
	err := ctx.Err()
	time.Sleep(time.Millisecond) // WaitDecide waits for it.
	f.left, f.errs = append(f.left, left), append(f.errs, err)
	return f.fakeAdmitter.Refund(ctx, r)
}

// TestARefundHasItsWholeBudget: a refund is sent on a live context with the
// whole of RefundBudget left, whatever the request had spent, and though its
// enclave has hung up.
func TestARefundHasItsWholeBudget(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		door := &refundContexts{fakeAdmitter: h.admitter}
		h.holder.Bind(door)
		ctx, hangUp := context.WithCancel(context.Background())
		h.rows.insert = func(context.Context) store.InsertOutcome {
			time.Sleep(DecideBudget) // Nothing of the request's budget is left.
			hangUp()
			return store.Failed
		}
		h.edge.ServeHTTP(httptest.NewRecorder(), request(c, ctx))
		h.edge.WaitDecide()
		if len(door.left) != 1 || door.left[0] != RefundBudget || door.errs[0] != nil {
			t.Errorf("a refund with %v left, %v, want one with %v", door.left, door.errs, RefundBudget)
		}
	})
}

// TestTheInFlightLimitIsPerLookupHash (decision 14): with the policy's
// limit of two and two of a key's requests between their admit and their
// answer, a third passes (inflight.key) without asking the owner; once
// they have answered, the key holds no entry and the next is admitted.
func TestTheInFlightLimitIsPerLookupHash(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		h.policy.GatewayAuthorizeMaxInFlightPerKey = 2
		release, entered := make(chan struct{}), make(chan struct{}, 2)
		released := sync.OnceFunc(func() { close(release) })
		defer released()
		var blocked atomic.Int32
		h.rows.insert = func(context.Context) store.InsertOutcome {
			// The first two hold their slots; one past the limit that got this
			// far answers at once, so the test fails rather than hangs.
			if blocked.Add(1) <= 2 {
				entered <- struct{}{}
				<-release
			}
			return store.Inserted
		}
		recs := make([]*httptest.ResponseRecorder, 2)
		var wg sync.WaitGroup
		for i := range recs {
			recs[i] = httptest.NewRecorder()
			wg.Add(1)
			go func() {
				defer wg.Done()
				h.edge.ServeHTTP(recs[i], request(c, context.Background()))
			}()
		}
		for range 2 {
			<-entered
		}
		third := h.send(t, c)
		asked, _, _ := h.admitter.seen()
		if third.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[PassInFlightKey] != 1 || len(asked) != 2 {
			t.Errorf("the third: %d, counts %+v, admits %d", third.Code, h.edge.DecideCounts(), len(asked))
		}
		released()
		wg.Wait()
		for i, rec := range recs {
			if rec.Code != http.StatusOK {
				t.Errorf("request %d: %d", i, rec.Code)
			}
		}
		if n := h.edge.decider.inflight.inFlight(lookupHashOf(c.body())); n != 0 {
			t.Fatalf("%d still in flight", n)
		}
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Inserted }
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Errorf("after the two answered: %d", rec.Code)
		}
	})
	var k inFlightKeys
	if k.enter("key", 0) || !k.enter("key", 1) || k.enter("key", 1) || !k.enter("other", 1) {
		t.Error("enter does not hold the limit per key")
	}
	k.leave("key")
	k.leave("other")
	if len(k.n) != 0 {
		t.Errorf("entries left: %v", k.n)
	}
}

// orderedShadowCache orders only the asynchronous shadow lookup, not the
// enforcing path's lookup or eviction. Neither path waits on the other in
// production, so a refusal can invalidate the cache before the shadow runs.
type orderedShadowCache struct {
	KeyCache
	allow <-chan struct{}
	read  chan struct{}
	once  sync.Once
}

func (c *orderedShadowCache) Lookup(hash string, at time.Time) gwstate.Read {
	<-c.allow
	r := c.KeyCache.Lookup(hash, at)
	c.once.Do(func() { close(c.read) })
	return r
}

// TestPythonsInFlightRefusalOfAnInFlightPassIsAPass: with the decide path
// and the full shadow both on, an inflight.key pass refused by Python's
// matching in-flight gate is passed.inflight.key, not a would-admit page;
// an owner.busy or owner.off pass that Python's gate refuses (Go's slot given
// back at the pass: its count of the key is zero while Python answers) is
// inflight_unchecked.<pass>, not a page either, and so is a
// workspace.not_enabled pass, before the gate (no slot taken, no owner
// asked).
// Other refusals still page when the shadow holds a warm key, after an
// owner pass too. If Python's
// enforcing eviction wins the race with the shadow lookup, the shadow must
// instead report stale.key: it cannot decide from an invalidated cache.
// Both orderings are intentional; neither may depend on goroutine scheduling.
func TestPythonsInFlightRefusalOfAnInFlightPassIsAPass(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	inFlight := errorBody(429, "rate_limited", "Too many concurrent requests for this API key")
	inFlightReserve := errorBody(429, "rate_limited", "Too many concurrent reserves for this API key")
	unknownRateLimited := errorBody(429, "rate_limited", "Too many concurrent writes for this API key")
	for _, tc := range []struct {
		name    string
		atLimit bool // a request of the key holds the one slot
		status  int
		body    []byte
		pass    string
		want    string
		pages   bool
		late    bool // Python's cache eviction happens before the shadow lookup
	}{
		{"in_flight_refusal", true, 429, inFlight, PassInFlightKey, ClassGoPassed + "." + PassInFlightKey, false, false},
		{"in_flight_reserve_refusal", true, 429, inFlightReserve, PassInFlightKey, ClassGoPassed + "." + PassInFlightKey, false, false},
		{"payment_required", true, 402, errorBody(402, "payment_required", "Insufficient credits"), PassInFlightKey,
			ClassWouldAdmit + ".402.payment_required", true, false},
		{"payment_required_after_eviction", true, 402, errorBody(402, "payment_required", "Insufficient credits"), PassInFlightKey,
			"stale.key", false, true},
		{"ingress_limiter", true, 429, errorBody(429, "rate_limited", "Rate limit exceeded"), PassInFlightKey,
			ClassWouldAdmit + ".429.rate_limited", true, false},
		{"unknown_rate_limited", true, 429, unknownRateLimited, PassInFlightKey,
			ClassWouldAdmit + ".429.rate_limited", true, false},
		{"window", true, 429, errorBody(429, "key_window_limit_exceeded", "API key daily spend limit exceeded; x"),
			PassInFlightKey, ClassWouldAdmit + ".429.key_window_limit_exceeded", true, false},
		{"owner_busy", false, 429, inFlight, PassOwnerBusy, ClassInFlightUnchecked + "." + PassOwnerBusy, false, false},
		{"owner_busy_reserve", false, 429, inFlightReserve, PassOwnerBusy, ClassInFlightUnchecked + "." + PassOwnerBusy, false, false},
		{"owner_off", false, 429, inFlight, PassOwnerOff, ClassInFlightUnchecked + "." + PassOwnerOff, false, false},
		{"owner_off_reserve", false, 429, inFlightReserve, PassOwnerOff, ClassInFlightUnchecked + "." + PassOwnerOff, false, false},
		{"owner_off_payment_required", false, 402, errorBody(402, "payment_required", "Insufficient credits"), PassOwnerOff,
			ClassWouldAdmit + ".402.payment_required", true, false},
		{"owner_off_ingress_limiter", false, 429, errorBody(429, "rate_limited", "Rate limit exceeded"), PassOwnerOff,
			ClassWouldAdmit + ".429.rate_limited", true, false},
		{"owner_off_unknown_rate_limited", false, 429, unknownRateLimited, PassOwnerOff,
			ClassWouldAdmit + ".429.rate_limited", true, false},
		{"workspace_not_enabled", false, 429, inFlight, PassWorkspaceNotEnabled,
			ClassInFlightUnchecked + "." + PassWorkspaceNotEnabled, false, false},
		{"workspace_not_enabled_reserve", false, 429, inFlightReserve, PassWorkspaceNotEnabled,
			ClassInFlightUnchecked + "." + PassWorkspaceNotEnabled, false, false},
		{"workspace_not_enabled_payment_required", false, 402, errorBody(402, "payment_required", "Insufficient credits"),
			PassWorkspaceNotEnabled, ClassWouldAdmit + ".402.payment_required", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				var mu sync.Mutex
				var alerts []string
				shadow := &DecideShadowConfig{Decides: &fakeDecides{}, Rows: &fakeRows{by: map[string]store.AuthorizationForCompare{}},
					SampleEvery: 1, ReadsPerSecond: 1e9, Alert: func(kind, _, what string) {
						mu.Lock()
						defer mu.Unlock()
						alerts = append(alerts, kind+"|"+what)
					}}
				h := newDecideEdgeWith(t, f, c, nil, shadow)
				allow, read := make(chan struct{}), make(chan struct{})
				h.edge.full.cfg.Cache = &orderedShadowCache{KeyCache: h.cache, allow: allow, read: read}
				if !tc.late {
					close(allow)
				}
				h.policy.GatewayAuthorizeMaxInFlightPerKey = 1
				release := make(chan struct{})
				var wg sync.WaitGroup
				if tc.atLimit {
					entered := make(chan struct{})
					var held atomic.Int32
					h.rows.insert = func(context.Context) store.InsertOutcome {
						if held.Add(1) == 1 {
							close(entered)
							<-release
						}
						return store.Inserted
					}
					wg.Add(1)
					go func() {
						defer wg.Done()
						h.edge.ServeHTTP(httptest.NewRecorder(), request(c, context.Background()))
					}()
					<-entered
				} else {
					owner := frontdoor.Busy
					if tc.pass == PassOwnerOff {
						owner = frontdoor.Off
					}
					h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
						return frontdoor.Authorized{Status: owner}
					}
					if tc.pass == PassWorkspaceNotEnabled {
						// The node's copy of the switch turns the workspace off:
						// a pass before the gate, with no slot taken.
						h.admitter.mu.Lock()
						h.admitter.off = map[string]bool{c.Facts.Key.WorkspaceID: true}
						h.admitter.mu.Unlock()
					}
				}
				answer := answerWith(tc.status, tc.body, "Retry-After", "1")
				var during atomic.Int64 // Go's count of the key while Python answers
				during.Store(-1)
				respond := func(w http.ResponseWriter) {
					if !tc.late {
						<-read
					}
					during.Store(h.edge.decider.inflight.inFlight(lookupHashOf(c.body())))
					answer(w)
				}
				h.python.respond.Store(&respond)
				rec := h.send(t, c)
				if tc.late {
					close(allow)
				}
				h.edge.WaitDecideShadow()
				close(release)
				wg.Wait()
				got := h.edge.DecideShadowCounts().Classes
				if rec.Code != tc.status || h.edge.DecideCounts().Passed[tc.pass] != 1 || got[tc.want] != 1 {
					t.Fatalf("Python's %d to a pass: edge %d, passes %v, classes %v, want %s", tc.status, rec.Code,
						h.edge.DecideCounts().Passed, got, tc.want)
				}
				// An owner pass gave its slot back before the request went on:
				// while Python answered, Go's count of the key held nothing,
				// which is what makes Python's in-flight 429 unchecked.
				if !tc.atLimit && during.Load() != 0 {
					t.Errorf("Go held %d slots of the key while Python answered a %s pass", during.Load(), tc.pass)
				}
				if asked, _, _ := h.admitter.seen(); tc.pass == PassWorkspaceNotEnabled && len(asked) != 0 {
					t.Errorf("a workspace the switch copy turns off asked the owner %d times", len(asked))
				}
				// The period's line (WaitDecideShadow logs it) counts a
				// would-admit and nothing else: its would_admit_python_refused is
				// fastpathwatch's i2 figure, which the I2 gate needs at zero.
				counted := regexp.MustCompile(` would_admit_python_refused=(\d+) `).FindAllStringSubmatch(h.logs.all(), -1)
				want := "0"
				if tc.pages {
					want = "1"
				}
				if len(counted) != 1 || counted[0][1] != want {
					t.Errorf("the period line's would-admit count %v, want %s", counted, want)
				}
				mu.Lock()
				defer mu.Unlock()
				if paged := len(alerts) == 1 && alerts[0] == AlertWouldAdmit+
					"|the edge would have answered an authorize Python refused: "+tc.want; paged != tc.pages ||
					(!tc.pages && len(alerts) != 0) {
					t.Errorf("alerts %q, want a page %v", alerts, tc.pages)
				}
			})
		})
	}
}

// TestTheDecideBudgetIsTheAdmitsDeadline (decision 12): the owner's admit
// gets a context whose deadline is DecideBudget after the request arrived,
// and an owner that answers nothing by then passes (budget.spent), with no
// insert and no refund (nothing was admitted); a budget already spent
// before the admit (a slow boot read) passes without asking the owner.
func TestTheDecideBudgetIsTheAdmitsDeadline(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		var deadline time.Time
		h.admitter.authorize = func(ctx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized {
			deadline, _ = ctx.Deadline()
			select {
			case <-ctx.Done():
			case <-time.After(DecideBudget + time.Second):
			}
			return frontdoor.Authorized{Status: frontdoor.Busy}
		}
		start := time.Now()
		rec := h.send(t, c)
		took := time.Since(start)
		_, refunds, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[PassBudgetSpent] != 1 || len(refunds) != 0 ||
			len(h.rows.inserted()) != 0 {
			t.Errorf("an owner past the budget: %d, counts %+v", rec.Code, h.edge.DecideCounts())
		}
		if d := deadline.Sub(start); d != DecideBudget || took != DecideBudget {
			t.Errorf("the admit's deadline %v after arrival, the pass after %v", d, took)
		}

		h = newDecideEdge(t, f, c, nil)
		b := bootsOf(t, f, c)
		b.slow = DecideBudget + 100*time.Millisecond
		h.edge.cfg.Boots, h.edge.cfg.BootWait = b, 2*DecideBudget
		rec = h.send(t, c)
		asked, _, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(asked) != 0 || h.edge.DecideCounts().Passed[PassBudgetSpent] != 1 {
			t.Errorf("a budget spent before the admit: %d, %d admits, counts %+v", rec.Code, len(asked),
				h.edge.DecideCounts())
		}
	})
}

// TestTheBudgetsAreTheContracts (decision 12): the worst answer comes 3.5 s
// after arrival (the decide budget, the insert's, its read-back's), which
// leaves the enclave's 25 s; any budget growing fails here.
func TestTheBudgetsAreTheContracts(t *testing.T) {
	if DecideBudget != 1500*time.Millisecond || store.InsertDeadline != 1500*time.Millisecond ||
		store.ReadBackDeadline != 500*time.Millisecond || RefundBudget != time.Second ||
		DecideBudget+store.InsertDeadline+store.ReadBackDeadline != 3500*time.Millisecond {
		t.Fatalf("decide %v, insert %v, read-back %v, refund %v", DecideBudget, store.InsertDeadline,
			store.ReadBackDeadline, RefundBudget)
	}
}

// TestAnEnclaveThatHangsUpDoesNotCancelTheAdmitOrTheInsert: the request's
// context ends while the owner admits and again while the store inserts;
// neither sees its context end (the admit keeps its budget's deadline, the
// insert none of the request's), so the hold is inserted under, not left.
func TestAnEnclaveThatHangsUpDoesNotCancelTheAdmitOrTheInsert(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	eol := endOfLifeOf(t, c)
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		ctx, hangUp := context.WithCancel(context.Background())
		var admitLive, insertLive, insertDeadline atomic.Bool
		h.admitter.authorize = func(actx context.Context, a frontdoor.AuthorizeOf) frontdoor.Authorized {
			hangUp()
			time.Sleep(50 * time.Millisecond)
			admitLive.Store(actx.Err() == nil)
			return frontdoor.Authorized{Status: frontdoor.Admitted, Envelope: c.Admitted.Envelope, EndOfLife: eol,
				Lease: "test-lease-0123456789a"}
		}
		h.rows.insert = func(ictx context.Context) store.InsertOutcome {
			time.Sleep(50 * time.Millisecond)
			_, has := ictx.Deadline()
			insertLive.Store(ictx.Err() == nil)
			insertDeadline.Store(has)
			return store.Inserted
		}
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, request(c, ctx))
		if ctx.Err() == nil || !admitLive.Load() || !insertLive.Load() || insertDeadline.Load() || rec.Code != http.StatusOK {
			t.Errorf("hung up %v: admit live %v, insert live %v (deadline %v), %d", ctx.Err() != nil, admitLive.Load(),
				insertLive.Load(), insertDeadline.Load(), rec.Code)
		}
	})
}

// TestAPassThatPythonRefusesEvictsTheKey (decision 2): a request the decide
// path passed after it read the key (the owner busy) that Python answers
// 401, 402, 403 or its pause 503 evicts the lookup hash and its workspace;
// Python's 402 for the key's own lifetime limit (key_limit_exceeded) evicts
// the key alone, its workspace's other keys and credit entry kept; a 402
// whose type is not read (an encoded body, or one past the bytes read) is
// taken for a credit refusal and evicts both; Python's other 503s and its
// 409 evict nothing; and the enclave gets Python's bytes whole, the ones read
// to tell a pause or a cap apart included, under Python's Content-Length or
// chunked as Python sent them. The bound is exact, with a declared length
// (a body declaring more is not read at all) or chunked: a cap refusal or a
// pause of maxRefusalHead bytes is read, one a byte longer is not, and
// neither is a whole one followed by anything.
func TestAPassThatPythonRefusesEvictsTheKey(t *testing.T) {
	pause := errorBody(503, "workspace_paused", pauseMessage)
	capped := errorBody(402, capRefusal, "API key spend limit exceeded")
	// The same refusal with its type after more than the bytes read.
	padded := append([]byte(`{"pad":"`+strings.Repeat("x", 5<<10)+`",`), errorBody(402, capRefusal, "x")[1:]...)
	atBound := capBodyOf(t, maxRefusalHead)
	const none, all, key = "", "all", "key"
	bubble.Test(t, func(t *testing.T) {
		for _, tc := range []struct {
			name    string
			status  int
			body    []byte
			headers []string
			evicts  string
		}{
			{"401", 401, errorBody(401, "invalid_api_key", "Invalid API key"), nil, all},
			{"402", 402, errorBody(402, "payment_required", "x"), nil, all},
			{"402 credit", 402, errorBody(402, creditRefusal, "Insufficient credits"), nil, all},
			{"402 the key's cap", 402, capped, nil, key},
			{"402 the key's cap, encoded", 402, capped, []string{"Content-Encoding", "identity"}, all},
			{"402 the key's cap past the bytes read", 402, padded, nil, all},
			{"402 the key's cap at the bound", 402, atBound, nil, key},
			{"402 the key's cap a byte past the bound", 402, capBodyOf(t, maxRefusalHead+1), nil, all},
			{"402 the key's cap at the bound, then more", 402, append(slices.Clone(atBound), 'x'), nil, all},
			{"503 pause at the bound", 503, pauseBodyOf(t, maxRefusalHead), nil, all},
			{"503 pause a byte past the bound", 503, pauseBodyOf(t, maxRefusalHead+1), nil, none},
			{"403", 403, errorBody(403, "forbidden", "x"), nil, all},
			{"503 pause", 503, pause, nil, all},
			{"503", 503, errorBody(503, "service_unavailable", unavailableMessage), nil, none},
			{"409", 409, errorBody(409, "conflict", "x"), nil, none},
		} {
			for _, chunked := range []bool{false, true} {
				name := tc.name
				if chunked {
					name += ", chunked"
				}
				h, c := baseDecide(t)
				h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Busy}
				}
				length := strconv.Itoa(len(tc.body))
				if chunked {
					length = ""
				}
				respond := func(w http.ResponseWriter) {
					w.Header().Set("Content-Type", "application/json")
					for i := 0; i+1 < len(tc.headers); i += 2 {
						w.Header().Set(tc.headers[i], tc.headers[i+1])
					}
					if !chunked {
						w.Header().Set("Content-Length", length)
					}
					w.WriteHeader(tc.status)
					if chunked {
						w.(http.Flusher).Flush()
					}
					_, _ = w.Write(tc.body)
				}
				h.python.respond.Store(&respond)
				rec := h.send(t, c)
				h.cache.mu.Lock()
				evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
					slices.Clone(h.cache.workspaces)
				h.cache.mu.Unlock()
				if rec.Code != tc.status || !bytes.Equal(rec.Body.Bytes(), tc.body) ||
					rec.Header().Get("Content-Length") != length {
					t.Errorf("%s: the enclave got %d, Content-Length %q, %s", name, rec.Code,
						rec.Header().Get("Content-Length"), rec.Body.Bytes())
				}
				evictedAs(t, name, tc.evicts, c, evicted, keys, workspaces)
			}
		}
	})
}

// evictedAs checks what a request's refusal evicted: "all" its lookup hash
// with its workspace, "key" its lookup hash alone, "" nothing.
func evictedAs(t *testing.T, name, evicts string, c authorizeCase, evicted, keys, workspaces []string) {
	t.Helper()
	var want bool
	switch evicts {
	case "all":
		want = slices.Equal(evicted, []string{c.Facts.Key.LookupHash}) &&
			slices.Equal(workspaces, []string{c.Facts.Key.WorkspaceID}) && len(keys) == 0
	case "key":
		want = slices.Equal(keys, []string{c.Facts.Key.LookupHash}) && len(evicted)+len(workspaces) == 0
	default:
		want = len(evicted)+len(keys)+len(workspaces) == 0
	}
	if !want {
		t.Errorf("%s: evicted %v with the workspace, %v alone, workspaces %v; want %q", name, evicted, keys,
			workspaces, evicts)
	}
}

// capBodyOf is Python's cap refusal at exactly n bytes, its message padded.
func capBodyOf(t *testing.T, n int) []byte {
	t.Helper()
	return errorBodyOf(t, http.StatusPaymentRequired, capRefusal, n)
}

// pauseBodyOf is Python's pause 503 at exactly n bytes, its type padded so
// its message stays the pause's.
func pauseBodyOf(t *testing.T, n int) []byte {
	t.Helper()
	pad := n - len(errorBody(503, "workspace_paused", pauseMessage)) - len(`,"pad":""`)
	b, _ := json.Marshal(map[string]any{"error": map[string]any{"code": 503, "message": pauseMessage,
		"type": "workspace_paused", "source": "router", "pad": strings.Repeat("x", pad)}})
	if len(b) != n {
		t.Fatalf("a pause of %d bytes, not %d", len(b), n)
	}
	return b
}

func errorBodyOf(t *testing.T, status int, kind string, n int) []byte {
	t.Helper()
	b := errorBody(status, kind, strings.Repeat("x", n-len(errorBody(status, kind, ""))))
	if len(b) != n {
		t.Fatalf("a refusal of %d bytes, not %d", len(b), n)
	}
	return b
}

// cutBody is a body that gives left bytes, then fails once with err, and
// then answers io.EOF: a failure that does not repeat.
type cutBody struct {
	io.ReadCloser
	left   int
	err    error
	failed bool
}

func (b *cutBody) Read(p []byte) (int, error) {
	if b.left == 0 {
		if !b.failed {
			b.failed = true
			return 0, b.err
		}
		return 0, io.EOF
	}
	p = p[:min(len(p), b.left)]
	n, err := b.ReadCloser.Read(p)
	b.left -= n
	return n, err
}

// cutTransport cuts an authorize's answer short after keep bytes (cutBody),
// with no length declared, so the edge passes it on chunked.
type cutTransport struct {
	base http.RoundTripper
	keep int
	err  error
}

func (c cutTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	resp, err := c.base.RoundTrip(r)
	if err != nil || !authorizeRoutes[r.URL.Path] {
		return resp, err
	}
	resp.Body = &cutBody{ReadCloser: resp.Body, left: c.keep, err: c.err}
	resp.ContentLength = -1
	resp.Header.Del("Content-Length")
	return resp, nil
}

// TestARefusalCutShortIsNotPassedOnWhole: a 402 or a 503 whose body fails
// before its end is not read (a 402 evicts the key with its workspace, a
// 503 nothing), and the failure passes on as it came, even from a body that
// would answer io.EOF to the next read: the proxy breaks the answer off, and
// the enclave never gets the bytes before the failure as a whole answer.
func TestARefusalCutShortIsNotPassedOnWhole(t *testing.T) {
	cut := errors.New("the answer was cut short")
	capped := errorBody(402, capRefusal, "API key spend limit exceeded")
	pause := errorBody(503, "workspace_paused", pauseMessage)
	bubble.Test(t, func(t *testing.T) {
		for _, tc := range []struct {
			status int
			body   []byte
			evicts bool
		}{{402, capped, true}, {503, pause, false}} {
			keep := len(tc.body) / 2
			resp := &http.Response{StatusCode: tc.status, ContentLength: -1, Header: http.Header{},
				Body: &cutBody{ReadCloser: io.NopCloser(bytes.NewReader(tc.body)), left: keep, err: cut}}
			want := evictNone
			if tc.evicts {
				want = evictAll
			}
			scope := readAnswerScope(resp, nil)
			if got, err := io.ReadAll(resp.Body); !errors.Is(err, cut) || !bytes.Equal(got, tc.body[:keep]) {
				t.Errorf("%d cut short: the body passed on gave %q, %v; want its first %d bytes, then the failure",
					tc.status, got, err, keep)
			}
			if got := scope.result(); got != want {
				t.Errorf("%d cut short: scope %d, want %d", tc.status, got, want)
			}

			h, c := baseDecide(t)
			h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
				return frontdoor.Authorized{Status: frontdoor.Busy}
			}
			answer := answerWith(tc.status, tc.body)
			h.python.respond.Store(&answer)
			h.edge.proxy.Transport = cutTransport{base: h.edge.proxy.Transport, keep: keep, err: cut}
			server, client := pipeEdgeServer(t, h.edge)
			req, err := http.NewRequest(http.MethodPost, server.URL+c.Request.Path, bytes.NewReader(c.body()))
			if err != nil {
				t.Fatal(err)
			}
			req.Header = c.header()
			got, readErr := func() ([]byte, error) {
				r, err := client.Do(req)
				if err != nil {
					return nil, err
				}
				defer func() { _ = r.Body.Close() }()
				if r.StatusCode != tc.status {
					t.Errorf("%d cut short: the enclave got %d", tc.status, r.StatusCode)
				}
				return io.ReadAll(r.Body)
			}()
			client.CloseIdleConnections()
			server.Close()
			h.edge.decider.refunds.Wait()
			h.edge.decider.mixPending.Wait()
			if readErr == nil || !bytes.Equal(got, tc.body[:keep]) {
				t.Errorf("%d cut short: the enclave read %q, %v; want the answer broken off after %d bytes",
					tc.status, got, readErr, keep)
			}
			h.cache.mu.Lock()
			evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
				slices.Clone(h.cache.workspaces)
			h.cache.mu.Unlock()
			evicts := ""
			if tc.evicts {
				evicts = "all"
			}
			evictedAs(t, fmt.Sprintf("%d cut short", tc.status), evicts, c, evicted, keys, workspaces)
		}
	})
}

// TestAnAnswerPassesOnAsItComes: reading what Python's answer says the
// cache holds stale holds nothing back. A 402 or a 503 whose body Python
// sends in two parts, the second only once the enclave has the first,
// reaches the enclave as it comes: its status, its headers and its first
// bytes before Python has finished, with a declared length or chunked, with
// the decide path on or with the decide shadow alone. Nothing is evicted
// before the body ends, and once it has, the eviction is the one the whole
// body calls for.
func TestAnAnswerPassesOnAsItComes(t *testing.T) {
	capped := errorBody(402, capRefusal, "API key spend limit exceeded")
	pause := errorBody(503, "workspace_paused", pauseMessage)
	bubble.Test(t, func(t *testing.T) {
		for _, tc := range []struct {
			name     string
			shadow   bool // the decide shadow alone, not the decide path
			status   int
			body     []byte
			declared bool
			evicts   string
		}{
			{"the decide path, a cap 402 of a declared length", false, 402, capped, true, "key"},
			{"the decide path, a cap 402 chunked", false, 402, capped, false, "key"},
			{"the decide path, a pause 503 of a declared length", false, 503, pause, true, "all"},
			{"the decide path, a pause 503 chunked", false, 503, pause, false, "all"},
			{"the shadow alone, a cap 402 of a declared length", true, 402, capped, true, "key"},
			{"the shadow alone, a pause 503 chunked", true, 503, pause, false, "all"},
		} {
			f := authorizeGoldens(t)
			c := authorizeCaseNamed(t, "answer:app_categories_empty")
			var edge *Edge
			var python *fakePython
			var cache *recordingCache
			var settle func()
			if tc.shadow {
				h := newFullEdge(t, f, c, nil, nil)
				edge, python, cache, settle = h.edge, h.python, h.cache, h.edge.WaitDecideShadow
			} else {
				h := newDecideEdge(t, f, c, nil)
				h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: frontdoor.Busy}
				}
				edge, python, cache = h.edge, h.python, h.cache
				settle = func() {
					h.edge.decider.refunds.Wait()
					h.edge.decider.mixPending.Wait()
				}
			}
			half := len(tc.body) / 2
			release := make(chan struct{})
			var once sync.Once
			let := func() { once.Do(func() { close(release) }) }
			respond := func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				if tc.declared {
					w.Header().Set("Content-Length", strconv.Itoa(len(tc.body)))
				}
				w.WriteHeader(tc.status)
				_, _ = w.Write(tc.body[:half])
				w.(http.Flusher).Flush()
				<-release
				_, _ = w.Write(tc.body[half:])
			}
			python.respond.Store(&respond)
			server, client := pipeEdgeServer(t, edge)
			t.Cleanup(let)
			req, err := http.NewRequest(http.MethodPost, server.URL+c.Request.Path, bytes.NewReader(c.body()))
			if err != nil {
				t.Fatal(err)
			}
			req.Header = c.header()
			type part struct {
				status int
				b      []byte
				err    error
			}
			first, rest := make(chan part, 1), make(chan part, 1)
			go func() {
				r, err := client.Do(req)
				if err != nil {
					first <- part{err: err}
					rest <- part{err: err}
					return
				}
				defer func() { _ = r.Body.Close() }()
				b := make([]byte, half)
				_, err = io.ReadFull(r.Body, b)
				first <- part{status: r.StatusCode, b: b, err: err}
				b, err = io.ReadAll(r.Body)
				rest <- part{b: b, err: err}
			}()
			select {
			case p := <-first:
				if p.err != nil || p.status != tc.status || !bytes.Equal(p.b, tc.body[:half]) {
					t.Errorf("%s: before Python finished, the enclave got %d %q, %v", tc.name, p.status, p.b, p.err)
				}
				synctest.Wait()
				cache.mu.Lock()
				early := len(cache.evicted) + len(cache.keys) + len(cache.workspaces)
				cache.mu.Unlock()
				if early != 0 {
					t.Errorf("%s: evicted before the body ended", tc.name)
				}
			case <-time.After(time.Minute):
				t.Errorf("%s: the enclave had no status or first bytes before Python finished", tc.name)
			}
			let()
			p := <-rest
			client.CloseIdleConnections()
			server.Close()
			settle()
			if p.err != nil || !bytes.Equal(p.b, tc.body[half:]) {
				t.Errorf("%s: the rest of the answer came as %q, %v", tc.name, p.b, p.err)
			}
			cache.mu.Lock()
			evicted, keys, workspaces := slices.Clone(cache.evicted), slices.Clone(cache.keys),
				slices.Clone(cache.workspaces)
			cache.mu.Unlock()
			evictedAs(t, tc.name, tc.evicts, c, evicted, keys, workspaces)
		}
	})
}

// TestAnAnswersTrailersPassAsPythonSentThem: reading a refusal's body
// takes nothing ahead of the proxy, so a trailer Python sends without
// announcing it (a chunked 402 or 503 of a few bytes) reaches the enclave
// unannounced, as a trailer, and no Trailer header appears that Python did
// not send; the eviction is the one the body calls for.
func TestAnAnswersTrailersPassAsPythonSentThem(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, tc := range []struct {
			status int
			body   []byte
			evicts string
		}{
			{402, errorBody(402, capRefusal, "API key spend limit exceeded"), "key"},
			{503, errorBody(503, "workspace_paused", pauseMessage), "all"},
		} {
			h, c := baseDecide(t)
			h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
				return frontdoor.Authorized{Status: frontdoor.Busy}
			}
			respond := func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				w.(http.Flusher).Flush()
				_, _ = w.Write(tc.body)
				w.Header().Set(http.TrailerPrefix+"X-Late", "after")
			}
			h.python.respond.Store(&respond)
			rec := h.send(t, c)
			got := rec.Result()
			if rec.Code != tc.status || !bytes.Equal(rec.Body.Bytes(), tc.body) || got.Header.Get("Trailer") != "" ||
				got.Trailer.Get("X-Late") != "after" {
				t.Errorf("%d: the enclave got %d, Trailer header %q, trailers %v, %s", tc.status, rec.Code,
					got.Header.Get("Trailer"), got.Trailer, rec.Body.Bytes())
			}
			h.cache.mu.Lock()
			evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
				slices.Clone(h.cache.workspaces)
			h.cache.mu.Unlock()
			evictedAs(t, fmt.Sprintf("%d with a trailer", tc.status), tc.evicts, c, evicted, keys, workspaces)
		}
	})
}

// TestAChunkedRefusalPastTheBoundIsSettledAtOnce: a chunked 402 is known
// not to be read as soon as maxRefusalHead+1 of its bytes have passed, as
// one declaring more is at once: the decide path evicts the key with its
// workspace before the enclave has those bytes, while Python has yet to send
// the rest, and nothing more is evicted when the body ends.
func TestAChunkedRefusalPastTheBoundIsSettledAtOnce(t *testing.T) {
	body := capBodyOf(t, 2*maxRefusalHead)
	var told []evictScope
	resp := &http.Response{StatusCode: 402, ContentLength: -1, Header: http.Header{},
		Body: io.NopCloser(bytes.NewReader(body))}
	s := readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
	if _, err := io.ReadFull(resp.Body, make([]byte, maxRefusalHead)); err != nil || len(told) != 0 ||
		s.result() != evictNone {
		t.Errorf("at the bound: %v, scope %d, told %v; want nothing known yet", err, s.result(), told)
	}
	if _, err := io.ReadFull(resp.Body, make([]byte, 1)); err != nil || !slices.Equal(told, []evictScope{evictAll}) ||
		s.result() != evictAll {
		t.Errorf("a byte past the bound: %v, scope %d, told %v; want the key and its workspace, at once",
			err, s.result(), told)
	}
	if _, err := io.ReadAll(resp.Body); err != nil || len(told) != 1 {
		t.Errorf("to its end: %v, told %v", err, told)
	}

	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
			return frontdoor.Authorized{Status: frontdoor.Busy}
		}
		release := make(chan struct{})
		var once sync.Once
		let := func() { once.Do(func() { close(release) }) }
		past := maxRefusalHead + 1
		respond := func(w http.ResponseWriter) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(402)
			w.(http.Flusher).Flush()
			_, _ = w.Write(body[:past])
			w.(http.Flusher).Flush()
			<-release
			_, _ = w.Write(body[past:])
		}
		h.python.respond.Store(&respond)
		server, client := pipeEdgeServer(t, h.edge)
		// Deferred after the close, so on any early return Python is let go
		// first and the close does not wait on a handler held at release.
		defer server.Close()
		defer client.CloseIdleConnections()
		defer let()
		req, err := http.NewRequest(http.MethodPost, server.URL+c.Request.Path, bytes.NewReader(c.body()))
		if err != nil {
			t.Fatal(err)
		}
		req.Header = c.header()
		type part struct {
			b   []byte
			err error
		}
		first, rest := make(chan part, 1), make(chan part, 1)
		go func() {
			r, err := client.Do(req)
			if err != nil {
				first <- part{err: err}
				rest <- part{err: err}
				return
			}
			defer func() { _ = r.Body.Close() }()
			b := make([]byte, past)
			_, err = io.ReadFull(r.Body, b)
			first <- part{b: b, err: err}
			b, err = io.ReadAll(r.Body)
			rest <- part{b: b, err: err}
		}()
		select {
		case p := <-first:
			h.cache.mu.Lock()
			evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
				slices.Clone(h.cache.workspaces)
			h.cache.mu.Unlock()
			if p.err != nil || !bytes.Equal(p.b, body[:past]) {
				t.Errorf("the enclave's first %d bytes: %d bytes, %v; want Python's", past, len(p.b), p.err)
			}
			evictedAs(t, "a chunked 402 past the bound, before its end", "all", c, evicted, keys, workspaces)
		case <-time.After(time.Minute):
			t.Error("the enclave did not have the first bytes before Python finished")
		}
		let()
		if p := <-rest; p.err != nil || !bytes.Equal(p.b, body[past:]) {
			t.Errorf("the rest of the answer came as %d bytes, %v; want %d bytes", len(p.b), p.err, len(body)-past)
		}
		// The server's close waits for the handler, so the decide path's
		// hand-off (it adds to mixPending) happens before the waits below.
		client.CloseIdleConnections()
		server.Close()
		h.edge.decider.refunds.Wait()
		h.edge.decider.mixPending.Wait()
		h.cache.mu.Lock()
		evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
			slices.Clone(h.cache.workspaces)
		h.cache.mu.Unlock()
		evictedAs(t, "a chunked 402 past the bound, after its end", "all", c, evicted, keys, workspaces)
	})
}

// closingBody gives its bytes, then holds a read until it is closed: that
// read then answers io.EOF, as a body whose close cuts a read short might,
// and Close returns only once the read it cut short has returned to its
// caller (returned).
type closingBody struct {
	r        io.Reader
	closed   chan struct{}
	returned chan struct{}
}

func (b *closingBody) Read(p []byte) (int, error) {
	if n, _ := b.r.Read(p); n > 0 {
		return n, nil
	}
	<-b.closed
	return 0, io.EOF
}

func (b *closingBody) Close() error {
	close(b.closed)
	<-b.returned
	return nil
}

// TestAScopeClosedDuringAReadIsNotReadWhole: a chunked 402 whose bytes so
// far are a whole cap refusal, closed while a read of what follows is held:
// the close ends the scope first, as not read (the key and its workspace),
// so the io.EOF the cut-short read then answers cannot make the body whole
// and the key alone. The read and the close run on two goroutines.
func TestAScopeClosedDuringAReadIsNotReadWhole(t *testing.T) {
	capped := errorBody(402, capRefusal, "API key spend limit exceeded")
	body := &closingBody{r: bytes.NewReader(capped), closed: make(chan struct{}), returned: make(chan struct{})}
	resp := &http.Response{StatusCode: 402, ContentLength: -1, Header: http.Header{}, Body: body}
	var mu sync.Mutex
	var told []evictScope
	s := readAnswerScope(resp, func(scope evictScope) {
		mu.Lock()
		defer mu.Unlock()
		told = append(told, scope)
	})
	if n, err := resp.Body.Read(make([]byte, 2*len(capped))); n != len(capped) || err != nil {
		t.Fatalf("the refusal's bytes: %d, %v", n, err)
	}
	read := make(chan error, 1)
	go func() {
		defer close(body.returned)
		_, err := resp.Body.Read(make([]byte, 16))
		read <- err
	}()
	if err := resp.Body.Close(); err != nil {
		t.Fatal(err)
	}
	if err := <-read; err != io.EOF {
		t.Errorf("the cut-short read answered %v", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if s.result() != evictAll || !slices.Equal(told, []evictScope{evictAll}) {
		t.Errorf("scope %d, told %v; want the key and its workspace, once", s.result(), told)
	}
}

// TestARefusalThatFailsAfterItsBytesIsNotReadWhole: a chunked 402 whose
// bytes are a whole cap refusal, and a chunked 503 whose bytes are Python's
// pause, each failing where it should end: a body that failed is not read,
// however whole its bytes look, so the 402 evicts the key with its
// workspace and the 503 nothing.
func TestARefusalThatFailsAfterItsBytesIsNotReadWhole(t *testing.T) {
	cut := errors.New("the answer was cut short")
	for _, tc := range []struct {
		status int
		body   []byte
		want   evictScope
	}{
		{402, errorBody(402, capRefusal, "API key spend limit exceeded"), evictAll},
		{503, errorBody(503, "workspace_paused", pauseMessage), evictNone},
	} {
		resp := &http.Response{StatusCode: tc.status, ContentLength: -1, Header: http.Header{},
			Body: &cutBody{ReadCloser: io.NopCloser(bytes.NewReader(tc.body)), left: len(tc.body), err: cut}}
		var told []evictScope
		s := readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
		if got, err := io.ReadAll(resp.Body); !errors.Is(err, cut) || !bytes.Equal(got, tc.body) {
			t.Errorf("%d failing after its bytes: the body passed on gave %q, %v; want its bytes, then the failure",
				tc.status, got, err)
		}
		if s.result() != tc.want || !slices.Equal(told, []evictScope{tc.want}) {
			t.Errorf("%d failing after its bytes: scope %d, told %v; want %d, once", tc.status, s.result(), told, tc.want)
		}
	}
}

// TestAnAnswerScopeReadsOnlyWhatItMust: a status that says what is stale
// alone (401, 403, 409, 200), and a 402 or a 503 whose body is not to be read
// (encoded, declaring more than maxRefusalHead bytes, or absent: nil or
// http.NoBody), is known at once, its body left as it is; any other 402 or
// 503 is watched as it passes, and
// known when its body ends: with a declared length, in the read that brings
// its last bytes, before they are passed on; closed before its end, as not
// read. The edge reads an answer for the decide shadow alone only while the
// shadow follows the request, not for a job it has given up.
func TestAnAnswerScopeReadsOnlyWhatItMust(t *testing.T) {
	for _, tc := range []struct {
		status   int
		length   int64
		encoding string
		watched  bool
		want     evictScope
	}{
		{401, 10, "", false, evictAll},
		{403, -1, "", false, evictAll},
		{409, 10, "", false, evictNone},
		{200, -1, "", false, evictNone},
		{402, maxRefusalHead + 1, "", false, evictAll},
		{503, maxRefusalHead + 1, "", false, evictNone},
		{402, 10, "gzip", false, evictAll},
		{503, 10, "identity", false, evictNone},
		{402, maxRefusalHead, "", true, evictNone},
		{402, -1, "", true, evictNone},
		{503, 10, "", true, evictNone},
	} {
		body := io.NopCloser(strings.NewReader("x"))
		resp := &http.Response{StatusCode: tc.status, ContentLength: tc.length, Header: http.Header{}, Body: body}
		if tc.encoding != "" {
			resp.Header.Set("Content-Encoding", tc.encoding)
		}
		var told []evictScope
		s := readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
		if watched := resp.Body != body; watched != tc.watched || s.result() != tc.want ||
			(len(told) == 1) == tc.watched {
			t.Errorf("%d of %d bytes, encoding %q: watched %v, scope %d, told %v; want watched %v, scope %d",
				tc.status, tc.length, tc.encoding, watched, s.result(), told, tc.watched, tc.want)
		}
	}
	for _, tc := range []struct {
		status int
		body   io.ReadCloser
		want   evictScope
	}{
		{402, nil, evictAll},
		{503, nil, evictNone},
		{402, http.NoBody, evictAll},
		{503, http.NoBody, evictNone},
	} {
		resp := &http.Response{StatusCode: tc.status, Header: http.Header{}, Body: tc.body}
		var told []evictScope
		s := readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
		if resp.Body != tc.body || s.result() != tc.want || !slices.Equal(told, []evictScope{tc.want}) {
			t.Errorf("%d with body %v: left as it was %v, scope %d, told %v; want left, scope %d, told once",
				tc.status, tc.body, resp.Body == tc.body, s.result(), told, tc.want)
		}
	}

	capped := errorBody(402, capRefusal, "API key spend limit exceeded")
	var told []evictScope
	resp := &http.Response{StatusCode: 402, ContentLength: int64(len(capped)), Header: http.Header{},
		Body: io.NopCloser(bytes.NewReader(capped))}
	readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
	if n, err := resp.Body.Read(make([]byte, 2*len(capped))); n != len(capped) || err != nil ||
		!slices.Equal(told, []evictScope{evictKey}) {
		t.Errorf("the read that brought a declared body's last bytes (%d, %v) told %v; want the key alone, once",
			n, err, told)
	}
	if _, err := resp.Body.Read(make([]byte, 1)); err != io.EOF || len(told) != 1 {
		t.Errorf("after its end: %v, told %v", err, told)
	}
	told = nil
	resp = &http.Response{StatusCode: 402, ContentLength: -1, Header: http.Header{},
		Body: io.NopCloser(bytes.NewReader(capped))}
	readAnswerScope(resp, func(scope evictScope) { told = append(told, scope) })
	if _, err := resp.Body.Read(make([]byte, 4)); err != nil || len(told) != 0 {
		t.Errorf("a body begun: %v, told %v", err, told)
	}
	if err := resp.Body.Close(); err != nil || !slices.Equal(told, []evictScope{evictAll}) {
		t.Errorf("a body closed before its end: %v, told %v; want the key and its workspace", err, told)
	}

	e := &Edge{}
	for _, abandoned := range []bool{false, true} {
		job := &fullJob{abandoned: abandoned}
		req := httptest.NewRequest(http.MethodPost, "/internal/gateway/authorize", nil)
		req = req.WithContext(context.WithValue(req.Context(), fullKey{}, job))
		body := io.NopCloser(bytes.NewReader(capped))
		resp := &http.Response{StatusCode: 402, ContentLength: -1, Header: http.Header{}, Body: body, Request: req}
		scope, followed := e.evictionFor(resp)
		if read := scope != nil || followed != nil || resp.Body != body; read == abandoned {
			t.Errorf("a job the shadow gave up %v: read %v (scope %v, job %v)", abandoned, read, scope, followed)
		}
	}
}

// TestTheDecidePathIsDark: off (no Decide, the default), the edge asks no
// owner and inserts nothing for a request it would decide; Python answers
// it. On but with the decide row off, it passes too (decide.off).
func TestTheDecidePathIsDark(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		upstream, _ := url.Parse(h.python.server.URL)
		f := authorizeGoldens(t)
		off, err := New(Config{Token: f.InternalToken, Upstream: upstream, Boots: bootsOf(t, f, c),
			Clock: func() time.Time { return c.at() }, Transport: h.python.transport, Admitter: h.holder})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(off.FlushPasses)
		if off.DecideOn() || off.decider != nil {
			t.Fatal("the default decides")
		}
		rec := httptest.NewRecorder()
		off.ServeHTTP(rec, request(c, context.Background()))
		asked, _, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(asked) != 0 || len(h.rows.inserted()) != 0 {
			t.Fatalf("off: %d, %d admits", rec.Code, len(asked))
		}
		view := DecideView{Rows: map[DecideKey]bool{}, ReadAt: c.at(), MaxAge: decideStaleness * DecideEvery}
		h.edge.decider.decides.current.Store(&view)
		if rec := h.send(t, c); rec.Code != http.StatusTeapot || h.edge.DecideCounts().Passed[PassDecideOff] != 1 {
			t.Fatalf("decide row off: %d %+v", rec.Code, h.edge.DecideCounts())
		}
		if _, err := New(Config{Token: "t", Upstream: upstream, Boots: &boots{}, Decide: &DecideConfig{}}); err == nil {
			t.Fatal("a decide path with no snapshot or policy was made")
		}
	})
}

// TestOnlyAdmitHandsOutADecision: the decision a Decided holds is named
// only in decide.go (shadowOnly), read through ForShadow only by the shadow
// (shadow_full.go), and no Decided is written unkeyed (which would set the
// field by position): the decide path, and the service and commands that
// run it, reach a decision only through Admit.
func TestOnlyAdmitHandsOutADecision(t *testing.T) {
	var files []string
	for _, pattern := range []string{"*.go", "../service/*.go", "../../cmd/*/*.go"} {
		matched, err := filepath.Glob(pattern)
		if err != nil {
			t.Fatal(err)
		}
		files = append(files, matched...)
	}
	fset := gotoken.NewFileSet()
	seen := map[string]bool{}
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		src, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		file, err := parser.ParseFile(fset, name, src, 0)
		if err != nil {
			t.Fatal(err)
		}
		seen["file:"+filepath.Dir(name)] = true
		ast.Inspect(file, func(n ast.Node) bool {
			switch x := n.(type) {
			case *ast.SelectorExpr:
				switch x.Sel.Name {
				case "ForShadow":
					seen["ForShadow"] = true
					if name != "shadow_full.go" {
						t.Errorf("%s: %s calls ForShadow", fset.Position(x.Pos()), name)
					}
				case "shadowOnly":
					if name != "decide.go" {
						t.Errorf("%s: %s names shadowOnly", fset.Position(x.Pos()), name)
					}
				case "Admit":
					seen["Admit"] = true
				}
			case *ast.KeyValueExpr:
				if id, ok := x.Key.(*ast.Ident); ok && id.Name == "shadowOnly" && name != "decide.go" {
					t.Errorf("%s: %s sets shadowOnly", fset.Position(x.Pos()), name)
				}
			case *ast.CompositeLit:
				typeName := ""
				switch ty := x.Type.(type) {
				case *ast.Ident:
					typeName = ty.Name
				case *ast.SelectorExpr:
					typeName = ty.Sel.Name
				}
				if typeName != "Decided" {
					return true
				}
				for _, elt := range x.Elts {
					if _, keyed := elt.(*ast.KeyValueExpr); !keyed {
						t.Errorf("%s: %s writes a Decided unkeyed", fset.Position(x.Pos()), name)
						break
					}
				}
			}
			return true
		})
	}
	if !seen["ForShadow"] || !seen["Admit"] || !seen["file:../service"] || !seen["file:../../cmd/fastpath"] {
		t.Fatalf("the positive control: %v", seen)
	}
}

// alerts records the alerts an edge raises, by kind.
type alerts struct {
	mu   sync.Mutex
	what map[string][]string
}

func (a *alerts) raise(kind, subject, what string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.what == nil {
		a.what = map[string][]string{}
	}
	a.what[kind] = append(a.what[kind], subject+": "+what)
}

func (a *alerts) taken() map[string][]string {
	a.mu.Lock()
	defer a.mu.Unlock()
	out := a.what
	a.what = nil
	return out
}

// TestUnavailableAnswersAreCountedByCodeAndAlerted (G12): an Unknown insert
// answers the 503, counted by the code the store reports, so a clock ahead
// of Spanner's (FailedPrecondition) is told from a lost commit answer
// (DeadlineExceeded). Each period with one raises AlertUnavailable with the
// period's counts by code; SustainedPeriods of them with no 200 between
// raise AlertUnavailableSustained, and a period with a 200 and none resets
// the run. A period of 200s alone raises nothing.
func TestUnavailableAnswersAreCountedByCodeAndAlerted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		var raised alerts
		h.edge.decider.cfg.Alert = raised.raise
		unknown := func(code codes.Code) {
			h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Unknown }, code
			if rec := h.send(t, c); rec.Code != http.StatusServiceUnavailable {
				t.Fatalf("an unknown insert: %d", rec.Code)
			}
		}
		h.edge.decider.flush()
		if got := raised.taken(); len(got) != 0 {
			t.Fatalf("an empty period alerts: %v", got)
		}
		h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Inserted }, codes.OK
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("an insert: %d", rec.Code)
		}
		h.edge.decider.flush()
		if got := raised.taken(); len(got) != 0 {
			t.Fatalf("a period of 200s alerts: %v", got)
		}
		unknown(codes.FailedPrecondition)
		unknown(codes.FailedPrecondition)
		unknown(codes.DeadlineExceeded)
		counts := h.edge.DecideCounts()
		if counts.Unavailable != 3 || !maps.Equal(counts.UnavailableByCode,
			map[string]int64{"failed_precondition": 2, "deadline_exceeded": 1}) {
			t.Fatalf("the counts: %+v", counts)
		}
		h.edge.decider.flush()
		if !strings.Contains(h.logs.all(), `fastpath edge decide: answered=0 read_back=0 unavailable=3 refunded=0 `+
			`refund_failed=0 unavailable_by_code={"deadline_exceeded":1,"failed_precondition":2} passed={} slow={}`) {
			t.Fatalf("the period's line: %s", h.logs.all())
		}
		got := raised.taken()
		if len(got) != 1 || len(got[AlertUnavailable]) != 1 ||
			!strings.Contains(got[AlertUnavailable][0], `edge decide: the edge answered 3 authorizes unavailable`) ||
			!strings.Contains(got[AlertUnavailable][0], `{"deadline_exceeded":1,"failed_precondition":2}`) {
			t.Fatalf("the first period's alerts: %v", got)
		}
		// Two more periods running: the third is sustained.
		unknown(codes.FailedPrecondition)
		h.edge.decider.flush()
		if got := raised.taken(); len(got) != 1 || len(got[AlertUnavailable]) != 1 {
			t.Fatalf("the second period's alerts: %v", got)
		}
		unknown(codes.FailedPrecondition)
		h.edge.decider.flush()
		got = raised.taken()
		if len(got) != 2 || len(got[AlertUnavailable]) != 1 || len(got[AlertUnavailableSustained]) != 1 ||
			!strings.Contains(got[AlertUnavailableSustained][0], `in 3 periods with no 200 between them`) ||
			!strings.Contains(got[AlertUnavailableSustained][0], `{"failed_precondition":1}`) {
			t.Fatalf("the third period's alerts: %v", got)
		}
		// A period with a 200 and no unavailable answer resets the run: the
		// next one is not sustained.
		h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Inserted }, codes.OK
		h.send(t, c)
		h.edge.decider.flush()
		unknown(codes.Unavailable)
		h.edge.decider.flush()
		if got := raised.taken(); len(got) != 1 || len(got[AlertUnavailable]) != 1 {
			t.Fatalf("after a quiet period: %v", got)
		}
	})
}

// TestUnavailableAmongAnswersStaysSustained: a period with 200s and an
// unavailable answer both adds to the run, so a fault that loses some of a
// busy node's inserts every minute is sustained by the third such period,
// however many inserts it answers. AlertUnavailable notifies no one
// (infra/fastpath_alerts.tf, fastpath_alert_kinds_unnotified), so under dense
// traffic only this rule makes a persistent partial fault page.
func TestUnavailableAmongAnswersStaysSustained(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		var raised alerts
		h.edge.decider.cfg.Alert = raised.raise
		period := func() map[string][]string {
			for range 3 {
				h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Inserted }, codes.OK
				if rec := h.send(t, c); rec.Code != http.StatusOK {
					t.Fatalf("an insert: %d", rec.Code)
				}
			}
			h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Unknown }, codes.DeadlineExceeded
			if rec := h.send(t, c); rec.Code != http.StatusServiceUnavailable {
				t.Fatalf("an unknown insert: %d", rec.Code)
			}
			h.edge.decider.flush()
			return raised.taken()
		}
		for i := 1; i < SustainedPeriods; i++ {
			if got := period(); len(got) != 1 || len(got[AlertUnavailable]) != 1 {
				t.Fatalf("period %d's alerts: %v", i, got)
			}
		}
		got := period()
		if len(got) != 2 || len(got[AlertUnavailable]) != 1 || len(got[AlertUnavailableSustained]) != 1 ||
			!strings.Contains(got[AlertUnavailableSustained][0], `in 3 periods with no 200 between them`) {
			t.Fatalf("the third mixed period's alerts: %v", got)
		}
	})
}

// TestSlowPassesAreCountedAndAlerted (decision 12, G12): a pass that spent
// more than SlowAtEdge at the edge before it was forwarded is counted
// at_edge, and under its phase (here a slow insert's, at_edge.admit), and
// one whose answer from Python, or the proxy's failure to reach it, came
// more than SlowInAll after its arrival is counted in_all; a period with
// either raises AlertSlowPass. At the contract's thresholds the same passes
// count neither.
func TestSlowPassesAreCountedAndAlerted(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		var raised alerts
		h.edge.decider.cfg.Alert = raised.raise
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Failed }
		if rec := h.send(t, c); rec.Code != http.StatusTeapot {
			t.Fatalf("a failed insert: %d", rec.Code)
		}
		h.edge.decider.flush()
		if c := h.edge.DecideCounts(); len(c.Slow) != 0 || len(raised.taken()) != 0 {
			t.Fatalf("a fast pass is slow: %+v", c)
		}
		// The insert takes the threshold, and nothing else any time: that is not
		// slow. A nanosecond more is, and the pass is slow in its admission.
		h.edge.decider.slowAtEdge = 100 * time.Millisecond
		insertTakes := func(took time.Duration) {
			h.rows.insert = func(context.Context) store.InsertOutcome {
				time.Sleep(took)
				return store.Failed
			}
			h.send(t, c)
		}
		insertTakes(100 * time.Millisecond)
		if got := h.edge.DecideCounts().Slow; len(got) != 0 {
			t.Fatalf("slow at the threshold: %v", got)
		}
		insertTakes(100*time.Millisecond + 1)
		if got := h.edge.DecideCounts().Slow; !maps.Equal(got, map[string]int64{"at_edge": 1, "at_edge.admit": 1}) {
			t.Fatalf("slow at the edge: %v", got)
		}
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Failed }
		h.edge.decider.slowAtEdge, h.edge.decider.slowInAll = SlowAtEdge, 100*time.Millisecond
		pythonTakes := func(took time.Duration) {
			respond := answerWith(http.StatusTeapot, []byte(`{"python":true}`))
			f := func(w http.ResponseWriter) {
				time.Sleep(took)
				respond(w)
			}
			h.python.respond.Store(&f)
			h.send(t, c)
		}
		pythonTakes(100 * time.Millisecond)
		if got := h.edge.DecideCounts().Slow["in_all"]; got != 0 {
			t.Fatalf("slow in all at the threshold: %d", got)
		}
		pythonTakes(100*time.Millisecond + 1)
		// Python not reached: it took the request and hung up with no answer,
		// and the proxy's failure is the pass's end.
		python, pl := newPipeServer(10041, false, nil, http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			time.Sleep(100*time.Millisecond + 1)
			panic(http.ErrAbortHandler)
		}))
		defer python.Close()
		transport := &http.Transport{DialContext: pl.dial}
		defer transport.CloseIdleConnections()
		h.edge.proxy.Transport = tracedTransport{base: transport}
		if rec := h.send(t, c); rec.Code != http.StatusBadGateway {
			t.Fatalf("Python not reached: %d", rec.Code)
		}
		if got := h.edge.DecideCounts().Slow; !maps.Equal(got, map[string]int64{"at_edge": 1, "at_edge.admit": 1,
			"in_all": 2}) {
			t.Fatalf("slow in all: %v", got)
		}
		h.edge.decider.flush()
		if !strings.Contains(h.logs.all(),
			`passed={"insert.failed":5} slow={"at_edge":1,"at_edge.admit":1,"in_all":2}`) {
			t.Fatalf("the period's line: %s", h.logs.all())
		}
		got := raised.taken()
		if len(got) != 1 || len(got[AlertSlowPass]) != 1 || !strings.Contains(got[AlertSlowPass][0],
			`forwarded passes over 1s at the edge (at_edge) or over 100ms in all (in_all): `+
				`{"at_edge":1,"at_edge.admit":1,"in_all":2}; each at_edge pass is counted again under the phase`) {
			t.Fatalf("the alerts: %v", got)
		}
	})
}

// slowBody is a request body whose first read waits: a caller that sends
// its body slowly.
type slowBody struct {
	r     io.Reader
	delay time.Duration
	once  sync.Once
}

func (b *slowBody) Read(p []byte) (int, error) {
	b.once.Do(func() { time.Sleep(b.delay) })
	return b.r.Read(p)
}

// TestASlowPassIsCountedUnderItsPhase: a pass slow at the edge is counted
// at_edge and under the phase it spent the most time in. A cold boot read
// (the boot's first, from the store) twice the threshold is the boot's,
// even when the pass is the pipeline's own (boot.signature, a body that is
// not the one signed), with no owner, insert or budget reason beside it;
// the next request reads the boot from the cache and counts nothing. A
// body read slowly is the body's. A fast pass counts nothing. Runs inside
// a synctest bubble with requests sent sequentially so
// every phase's duration is exact and zero outside the delayed step.
func TestASlowPassIsCountedUnderItsPhase(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		const threshold = 100 * time.Millisecond
		unsigned := func(body io.Reader) *http.Request {
			req := request(c, context.Background())
			req.Body, req.ContentLength = io.NopCloser(body), -1
			return req
		}
		send := func(h *decideEdge, req *http.Request) int {
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			h.edge.decider.refunds.Wait()
			return rec.Code
		}

		// A fast pass: the insert fails, the boot read and the body take no
		// time, and the contract's threshold holds.
		h := newDecideEdge(t, f, c, nil)
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Failed }
		if code := h.send(t, c).Code; code != http.StatusTeapot || h.edge.DecideCounts().Passed[PassInsertFailed] != 1 {
			t.Fatalf("a failed insert: %d, counts %+v", code, h.edge.DecideCounts())
		}
		if got := h.edge.DecideCounts().Slow; len(got) != 0 {
			t.Fatalf("a fast pass is slow: %v", got)
		}

		// A cold boot read twice the threshold, the pipeline passing on the
		// signature: the boot's, with zero fake-clock time outside the boot read.
		h = newDecideEdge(t, f, c, nil)
		var raised alerts
		h.edge.decider.cfg.Alert = raised.raise
		b := bootsOf(t, f, c)
		second := b.by[c.Boot.Kid]
		second.Kid = "other-boot"
		b.by[second.Kid] = second
		b.slow = 2 * threshold
		h.edge.cfg.Boots, h.edge.decider.slowAtEdge = b, threshold
		body := append(c.body(), ' ')
		if code := send(h, unsigned(bytes.NewReader(body))); code != http.StatusTeapot {
			t.Fatalf("a cold boot read: %d", code)
		}
		counts := h.edge.DecideCounts()
		if !maps.Equal(counts.Passed, map[string]int64{PassBootSignature: 1}) || b.reads.Load() != 1 ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 1, "at_edge.boot": 1}) ||
			slowOwnTotal(h.edge.decider) != 0 {
			t.Fatalf("a cold boot read: %d reads, own %d, counts %+v", b.reads.Load(),
				slowOwnTotal(h.edge.decider), counts)
		}
		// The boot is cached now (BootTTL): the same request is fast.
		send(h, unsigned(bytes.NewReader(body)))
		counts = h.edge.DecideCounts()
		if counts.Passed[PassBootSignature] != 2 || b.reads.Load() != 1 ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 1, "at_edge.boot": 1}) ||
			slowOwnTotal(h.edge.decider) != 0 {
			t.Fatalf("a cached boot: %d reads, own %d, counts %+v", b.reads.Load(),
				slowOwnTotal(h.edge.decider), counts)
		}
		h.edge.decider.flush()
		if !strings.Contains(h.logs.all(), `passed={"boot.signature":2} slow={"at_edge":1,"at_edge.boot":1}`) {
			t.Fatalf("the period's line: %s", h.logs.all())
		}
		// Slow only by the boot read, alone in its window: counted, not the
		// edge's own, and no alert.
		expectSlowBootAlert(t, &raised, "a lone slow boot read", false, 0)
		h.edge.decider.flush()
		expectSlowBootAlert(t, &raised, "the period after a slow boot read", false, 0)
		// A second cold boot read (a fresh boot, not cached) in a later period
		// within ten alerts, counting both at_edge.boot passes in the window.
		other := unsigned(bytes.NewReader(body))
		other.Header.Set(BootHeader, "kid="+second.Kid+",sig="+
			base64.RawURLEncoding.EncodeToString(make([]byte, ed25519.SignatureSize)))
		if code := send(h, other); code != http.StatusTeapot {
			t.Fatalf("a second cold boot read: %d", code)
		}
		counts = h.edge.DecideCounts()
		if counts.Passed[PassBootSignature] != 3 || b.reads.Load() != 2 ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 2, "at_edge.boot": 2}) ||
			slowOwnTotal(h.edge.decider) != 0 {
			t.Fatalf("a second cold boot read: %d reads, own %d, counts %+v", b.reads.Load(),
				slowOwnTotal(h.edge.decider), counts)
		}
		h.edge.decider.flush()
		expectSlowBootAlert(t, &raised, "a second slow boot read", true, 2)

		// A body whose read takes twice the threshold, the insert failing: the
		// body's.
		h = newDecideEdge(t, f, c, nil)
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Failed }
		h.edge.decider.slowAtEdge = threshold
		req := request(c, context.Background())
		req.Body = io.NopCloser(&slowBody{r: bytes.NewReader(c.body()), delay: 2 * threshold})
		if code := send(h, req); code != http.StatusTeapot {
			t.Fatalf("a slow body: %d", code)
		}
		counts = h.edge.DecideCounts()
		if !maps.Equal(counts.Passed, map[string]int64{PassInsertFailed: 1}) ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 1, "at_edge.body": 1}) {
			t.Fatalf("a slow body: counts %+v", counts)
		}
	})
}

// TestTheSlowPhaseIsTheLongest: slowPhase names the phase between two
// marks that took the most time, the earlier of two that took the same,
// whichever phase the pass crossed the threshold in.
func TestTheSlowPhaseIsTheLongest(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	at := func(ms int) time.Time { return t0.Add(time.Duration(ms) * time.Millisecond) }
	for _, tc := range []struct {
		name                             string
		read, checked, routed, forwarded int
		phase                            string
	}{
		{"body", 900, 950, 951, 1100, SlowPhaseBody},
		{"boot", 1, 1300, 1301, 1302, SlowPhaseBoot},
		{"decide", 1, 2, 1200, 1201, SlowPhaseDecide},
		{"admit", 1, 2, 3, 1600, SlowPhaseAdmit},
		// Crossed 1 s in the boot read, but the body took longer.
		{"longest, not crossing", 600, 1100, 1101, 1102, SlowPhaseBody},
		{"a tie is the earlier", 1, 601, 602, 1202, SlowPhaseBoot},
		{"all instant", 0, 0, 0, 0, SlowPhaseBody},
	} {
		m := edgeMarks{arrived: t0, read: at(tc.read), checked: at(tc.checked)}
		if got := slowPhase(m, at(tc.routed), at(tc.forwarded)); got != tc.phase {
			t.Errorf("%s: %s, want %s", tc.name, got, tc.phase)
		}
	}
}

// TestAPassIsTheEdgesOwnButForItsBodyOrBoot: a pass slow at the edge is the
// edge's own unless its time went to the body's read or the boot read:
// decide and admit always are; the body's is when what followed the read
// was over the threshold by itself; and the boot's is when its time outside
// the boot read (the body's read plus what followed the boot check) was
// over the threshold by itself.
func TestAPassIsTheEdgesOwnButForItsBodyOrBoot(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	at := func(ms int) time.Time { return t0.Add(time.Duration(ms) * time.Millisecond) }
	for _, tc := range []struct {
		name                     string
		phase                    string
		read, checked, forwarded int
		own                      bool
	}{
		{"the body's, little after it", SlowPhaseBody, 1100, 1120, 1150, false},
		{"the body's, the threshold after it", SlowPhaseBody, 1100, 1500, 2100, false},
		{"the body's, more after it", SlowPhaseBody, 1500, 1550, 2501, true},
		{"the boot's, little outside it", SlowPhaseBoot, 1, 1300, 1310, false},
		{"the boot's, the threshold outside it", SlowPhaseBoot, 400, 1500, 2100, false},
		{"the boot's, more outside it, split around the check", SlowPhaseBoot, 600, 2000, 2401, true},
		{"the boot's, more outside it, all after the check", SlowPhaseBoot, 0, 1500, 2501, true},
		{"the admission's, under the threshold after the read", SlowPhaseAdmit, 450, 460, 1050, true},
		{"the decide pipeline's", SlowPhaseDecide, 1, 2, 1200, true},
	} {
		m := edgeMarks{arrived: t0, read: at(tc.read), checked: at(tc.checked)}
		if got := ownSlow(tc.phase, m, at(tc.forwarded), time.Second); got != tc.own {
			t.Errorf("%s: %t, want %t", tc.name, got, tc.own)
		}
	}
}

// expectSlowAlert checks what a flush raised: nothing, or one AlertSlowPass
// whose message counts recent at_edge.body passes in the last ten periods.
func expectSlowAlert(t *testing.T, raised *alerts, step string, alerted bool, recent int) {
	t.Helper()
	got := raised.taken()
	if !alerted {
		if len(got) != 0 {
			t.Fatalf("%s: alerted %v", step, got)
		}
		return
	}
	if len(got) != 1 || len(got[AlertSlowPass]) != 1 || !strings.Contains(got[AlertSlowPass][0],
		fmt.Sprintf("; at_edge.body in the last 10 periods: %d", recent)) {
		t.Fatalf("%s: the alerts %v", step, got)
	}
}

// expectSlowBootAlert checks what a flush raised: nothing, or one
// AlertSlowPass whose message counts recent at_edge.boot passes in the last
// ten periods.
func expectSlowBootAlert(t *testing.T, raised *alerts, step string, alerted bool, recent int) {
	t.Helper()
	got := raised.taken()
	if !alerted {
		if len(got) != 0 {
			t.Fatalf("%s: alerted %v", step, got)
		}
		return
	}
	if len(got) != 1 || len(got[AlertSlowPass]) != 1 || !strings.HasSuffix(got[AlertSlowPass][0],
		fmt.Sprintf("; at_edge.boot in the last 10 periods: %d", recent)) {
		t.Fatalf("%s: the alerts %v", step, got)
	}
}

// slowOwnTotal is the decide path's own slow passes since it started.
func slowOwnTotal(dp *decider) int64 {
	dp.mu.Lock()
	defer dp.mu.Unlock()
	return dp.total.slowOwn
}

// TestALoneSlowBodyReadRaisesNoAlert: a request whose body the edge reads
// slowly is counted at_edge and at_edge.body, not as the edge's own, and
// alone raises no AlertSlowPass. One whose body's read was its longest
// phase but whose time after the read was over the threshold too is the
// edge's own and raises it at once, as a pass slow in all does alone in its
// period. The threshold leaves a loaded runner's time after a read well
// under it.
func TestALoneSlowBodyReadRaisesNoAlert(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		const threshold = 250 * time.Millisecond
		var raised alerts
		failed := func(context.Context) store.InsertOutcome { return store.Failed }
		edge := func() *decideEdge {
			h := newDecideEdge(t, f, c, nil)
			h.edge.decider.cfg.Alert = raised.raise
			h.edge.decider.slowAtEdge = threshold
			h.rows.insert = failed
			return h
		}
		slow := func(h *decideEdge, delay time.Duration) {
			t.Helper()
			req := request(c, context.Background())
			req.Body = io.NopCloser(&slowBody{r: bytes.NewReader(c.body()), delay: delay})
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			h.edge.decider.refunds.Wait()
			if rec.Code != http.StatusTeapot {
				t.Fatalf("a slow body: %d", rec.Code)
			}
		}

		// A lone one: counted, not the edge's own, the period's line says so,
		// and no alert.
		h := edge()
		slow(h, 2*threshold)
		if got, own := h.edge.DecideCounts().Slow, slowOwnTotal(h.edge.decider); own != 0 ||
			!maps.Equal(got, map[string]int64{"at_edge": 1, "at_edge.body": 1}) {
			t.Fatalf("a slow body: %v, own %d", got, own)
		}
		h.edge.decider.flush()
		if !strings.Contains(h.logs.all(), `passed={"insert.failed":1} slow={"at_edge":1,"at_edge.body":1}`) {
			t.Fatalf("the period's line: %s", h.logs.all())
		}
		expectSlowAlert(t, &raised, "a lone slow body", false, 0)

		// The body's read the longest phase, and the insert's wait after it
		// over the threshold too: the edge's own, alerted at once.
		h = edge()
		h.rows.insert = func(context.Context) store.InsertOutcome {
			time.Sleep(3 * threshold / 2)
			return store.Failed
		}
		slow(h, 3*threshold)
		if got, own := h.edge.DecideCounts().Slow, slowOwnTotal(h.edge.decider); own != 1 ||
			!maps.Equal(got, map[string]int64{"at_edge": 1, "at_edge.body": 1}) {
			t.Fatalf("a slow body and a slow insert: %v, own %d", got, own)
		}
		h.edge.decider.flush()
		expectSlowAlert(t, &raised, "a slow body and a slow insert", true, 1)

		// Python's answer past SlowInAll, alone in its period: alerted at once.
		h = edge()
		h.edge.decider.slowInAll = 0
		h.python.respond.Store(func() *func(http.ResponseWriter) {
			respond := answerWith(http.StatusTeapot, []byte(`{"python":true}`))
			f := func(w http.ResponseWriter) {
				time.Sleep(time.Millisecond)
				respond(w)
			}
			return &f
		}())
		h.send(t, c)
		if got := h.edge.DecideCounts().Slow; !maps.Equal(got, map[string]int64{"in_all": 1}) {
			t.Fatalf("slow in all: %v", got)
		}
		h.edge.decider.flush()
		expectSlowAlert(t, &raised, "slow in all", true, 0)
	})
}

// TestALoneSlowBootReadRaisesNoAlert: a cold boot read that runs past
// BootWait is counted at_edge and at_edge.boot with passed carrying
// boot.unread, not as the edge's own, and alone raises no AlertSlowPass.
// A pass whose boot read is its longest phase but whose time outside it
// (here a slow body read) is over the threshold is the edge's own and
// raises AlertSlowPass at once, with slowOwn 1, and only in its period.
// Runs inside a synctest bubble with requests sent
// sequentially so phase durations are exact under the fake clock.
func TestALoneSlowBootReadRaisesNoAlert(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		const threshold = 150 * time.Millisecond
		var raised alerts
		edge := func() (*decideEdge, *boots) {
			h := newDecideEdge(t, f, c, nil)
			h.edge.decider.cfg.Alert = raised.raise
			h.edge.decider.slowAtEdge = threshold
			b := bootsOf(t, f, c)
			h.edge.cfg.Boots = b
			return h, b
		}

		// End-to-end boot.unread: under the fake clock the read hits BootWait
		// (2*threshold = 300 ms) with zero time outside the boot phase.
		h, b := edge()
		h.edge.cfg.BootWait = 2 * threshold
		b.slow = 5 * threshold
		if rec := h.send(t, c); rec.Code != http.StatusTeapot {
			t.Fatalf("a boot read past BootWait: %d", rec.Code)
		}
		counts := h.edge.DecideCounts()
		if b.reads.Load() != 1 || !maps.Equal(counts.Passed, map[string]int64{PassBootUnread: 1}) ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 1, "at_edge.boot": 1}) ||
			slowOwnTotal(h.edge.decider) != 0 {
			t.Fatalf("a boot read past BootWait: %d reads, own %d, counts %+v", b.reads.Load(),
				slowOwnTotal(h.edge.decider), counts)
		}
		h.edge.decider.flush()
		if !strings.Contains(h.logs.all(), `passed={"boot.unread":1} slow={"at_edge":1,"at_edge.boot":1}`) {
			t.Fatalf("the period's line: %s", h.logs.all())
		}
		expectSlowBootAlert(t, &raised, "a lone boot read past BootWait", false, 0)

		// End-to-end own boot: under the fake clock the body read takes
		// 2*threshold (300 ms, clearly over threshold), the boot read takes
		// 4*threshold (600 ms, clearly longer than the body read), and the
		// rest takes 0, so it alerts at once with slowOwn 1. The 900 ms total
		// also passes SlowPass (500 ms), starting the pass-log writer that
		// newDecideEdgeWith's FlushPasses cleanup closes.
		h, b = edge()
		b.slow = 4 * threshold
		req := request(c, context.Background())
		req.Body = io.NopCloser(&slowBody{r: bytes.NewReader(append(c.body(), ' ')), delay: 2 * threshold})
		req.ContentLength = -1
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, req)
		h.edge.decider.refunds.Wait()
		h.edge.decider.mixPending.Wait()
		h.edge.decider.choices.pending.Wait()
		if rec.Code != http.StatusTeapot {
			t.Fatalf("an own slow boot read: %d", rec.Code)
		}
		counts = h.edge.DecideCounts()
		if b.reads.Load() != 1 || !maps.Equal(counts.Passed, map[string]int64{PassBootSignature: 1}) ||
			!maps.Equal(counts.Slow, map[string]int64{"at_edge": 1, "at_edge.boot": 1}) ||
			slowOwnTotal(h.edge.decider) != 1 {
			t.Fatalf("an own slow boot read: %d reads, own %d, counts %+v", b.reads.Load(),
				slowOwnTotal(h.edge.decider), counts)
		}
		h.edge.decider.flush()
		expectSlowBootAlert(t, &raised, "an own slow boot read", true, 1)
		h.edge.decider.flush()
		expectSlowBootAlert(t, &raised, "the period after an own slow boot read", false, 0)
	})
}

// TestSlowBodyReadsAlertInPairsWithinTenPeriods: the window, on counts made
// as a pass makes them, with no timing. A lone at_edge.body raises nothing;
// another within ten periods raises AlertSlowPass, the current period and
// the nine before counted and not one ten before; two in one period raise
// it. The edge's own slow pass raises it at once and only in its period,
// and is no at_edge.body for the window: a lone body pass after it raises
// nothing.
func TestSlowBodyReadsAlertInPairsWithinTenPeriods(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		var raised alerts
		dp.cfg.Alert = raised.raise
		body := func(n int) {
			for range n {
				dp.count(func(t *decideTally) { t.slow["at_edge"]++; t.slow["at_edge."+SlowPhaseBody]++ })
			}
		}
		own := func(phase string) {
			dp.count(func(t *decideTally) { t.slow["at_edge"]++; t.slow["at_edge."+phase]++; t.slowOwn++ })
		}
		quiet := func(periods int) {
			for range periods {
				dp.flush()
			}
		}
		step := func(name string, alerted bool, recent int) {
			t.Helper()
			dp.flush()
			expectSlowAlert(t, &raised, name, alerted, recent)
		}

		body(1)
		step("a lone body read", false, 0)
		body(1)
		step("a second in the next period", true, 2)
		quiet(8)
		body(1)
		step("a second nine periods on", true, 2)
		quiet(9)
		body(1)
		step("one ten periods on", false, 0)
		quiet(10)
		body(2)
		step("two in one period", true, 2)
		quiet(10)
		own(SlowPhaseBoot)
		step("the edge's own boot read", true, 0)
		step("the period after it", false, 0)
		own(SlowPhaseAdmit)
		step("the edge's own admission", true, 0)
		quiet(2)
		body(1)
		step("a lone body read after the edge's own", false, 0)
	})
}

// TestSlowBootReadsAlertInPairsWithinTenPeriods: the boot window, on counts
// made as a pass makes them, with no timing. A lone at_edge.boot raises
// nothing; another (and a third) within ten periods raises AlertSlowPass,
// the current period and the nine before counted and not one ten before;
// two in one period raise it. Body and boot passes do not pair with each
// other, in separate periods or in the same period. An own boot pass
// (slowOwn set) still raises AlertSlowPass at once and only in its period.
func TestSlowBootReadsAlertInPairsWithinTenPeriods(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		var raised alerts
		dp.cfg.Alert = raised.raise
		body := func(n int) {
			for range n {
				dp.count(func(t *decideTally) { t.slow["at_edge"]++; t.slow["at_edge."+SlowPhaseBody]++ })
			}
		}
		boot := func(n int) {
			for range n {
				dp.count(func(t *decideTally) { t.slow["at_edge"]++; t.slow["at_edge."+SlowPhaseBoot]++ })
			}
		}
		own := func(phase string) {
			dp.count(func(t *decideTally) { t.slow["at_edge"]++; t.slow["at_edge."+phase]++; t.slowOwn++ })
		}
		quiet := func(periods int) {
			for range periods {
				dp.flush()
			}
		}
		step := func(name string, alerted bool, recent int) {
			t.Helper()
			dp.flush()
			expectSlowBootAlert(t, &raised, name, alerted, recent)
		}

		boot(1)
		step("a lone boot read", false, 0)
		boot(1)
		step("a second in the next period", true, 2)
		boot(1)
		step("a third in the next period", true, 3)
		quiet(8)
		boot(1)
		step("a second nine periods on", true, 2)
		quiet(9)
		boot(1)
		step("one ten periods on", false, 0)
		quiet(10)
		boot(2)
		step("two in one period", true, 2)
		quiet(10)
		body(1)
		step("a lone body read before a boot read", false, 0)
		boot(1)
		step("a lone boot read after a body read", false, 0)
		quiet(10)
		body(1)
		boot(1)
		step("a body and a boot in the same period", false, 0)
		quiet(10)
		own(SlowPhaseBoot)
		step("the edge's own boot read", true, 1)
		step("the period after it", false, 0)
	})
}

// TestTheDecideLineCountsItsPeriodAlone: each period's line carries that
// period's counts, totals not carried over, so a span's lines add up to its
// counts; DecideCounts keeps the totals.
func TestTheDecideLineCountsItsPeriodAlone(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		h.send(t, c)
		h.edge.decider.flush()
		h.edge.decider.flush()
		lines := h.logs.all()
		if !strings.Contains(lines, "fastpath edge decide: answered=1 ") ||
			!strings.Contains(lines, "fastpath edge decide: answered=0 ") || h.edge.DecideCounts().Answered != 1 {
			t.Fatalf("the periods' lines: %s", lines)
		}
	})
}

func TestCodeNames(t *testing.T) {
	for code, want := range map[codes.Code]string{codes.OK: "ok", codes.FailedPrecondition: "failed_precondition",
		codes.DeadlineExceeded: "deadline_exceeded", codes.Unavailable: "unavailable", codes.Code(99): "code(99)"} {
		if got := codeName(code); got != want {
			t.Errorf("%v: %q, want %q", code, got, want)
		}
	}
}

// TestSparseUnavailableAnswersAreSustained: a fault that turns every decided
// request into the 503, under traffic too sparse for every period to see
// one (a request every few minutes a node), is sustained all the same: the
// periods that decided nothing between them neither add to the run nor end
// it.
func TestSparseUnavailableAnswersAreSustained(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		var raised alerts
		h.edge.decider.cfg.Alert = raised.raise
		h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Unknown },
			codes.FailedPrecondition
		sustained := 0
		for range SustainedPeriods {
			if rec := h.send(t, c); rec.Code != http.StatusServiceUnavailable {
				t.Fatalf("an unknown insert: %d", rec.Code)
			}
			h.edge.decider.flush()
			sustained += len(raised.taken()[AlertUnavailableSustained])
			// Two periods that decided nothing.
			h.edge.decider.flush()
			h.edge.decider.flush()
			if got := raised.taken(); len(got) != 0 {
				t.Fatalf("an empty period alerts: %v", got)
			}
		}
		if sustained != 1 {
			t.Fatalf("%d sustained alerts over %d sparse unavailable periods, want 1", sustained, SustainedPeriods)
		}
	})
}

// TestAnEnforcingWindowedKeyIsNeverAdmittedUnread (docs/design/
// fast-admission-e2-key-windows.md section 4.2): under every mode, enforce
// included, a key whose windows Python's authorize enforces passes
// (key_window.unread) without asking the owner when the decide path has no
// window reader; an alert-only key the mode covers is answered as an
// uncapped one, and under off it passes with its reason.
func TestAnEnforcingWindowedKeyIsNeverAdmittedUnread(t *testing.T) {
	f := authorizeGoldens(t)
	base := authorizeCaseNamed(t, "answer:app_categories_empty")
	enforcing := map[string]any{"limit_daily_microdollars": 5000}
	alertOnly := map[string]any{"limit_daily_microdollars": 5000, "budget_alert_only": true}
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name   string
			fields map[string]any
			mode   string
			pass   string
		}{
			{"enforcing, enforce", enforcing, routingsnapshot.KeyWindowsEnforce, keywindow.PassUnread},
			{"enforcing, alert", enforcing, routingsnapshot.KeyWindowsAlert, PassKeyWindow},
			{"enforcing, absent", enforcing, "", PassKeyWindow},
			{"alert only, absent", alertOnly, "", PassKeyWindowAlert},
			{"alert only, alert", alertOnly, routingsnapshot.KeyWindowsAlert, ""},
			{"alert only, enforce", alertOnly, routingsnapshot.KeyWindowsEnforce, ""},
		} {
			c := base
			body := keyBodyWith(t, c, v.fields)
			c.Key.KeyBody = &body
			h := newDecideEdge(t, f, c, nil)
			if v.mode != "" {
				mode := v.mode
				h.policy.FastpathPilotKeyWindows = &mode
			}
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 {
					t.Errorf("%s: %d, %d admits, passed %v; want a pass %q", v.name, rec.Code, len(admits), counts.Passed,
						v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || counts.Answered != 1 {
				t.Errorf("%s: %d, %d admits, passed %v; want answered", v.name, rec.Code, len(admits), counts.Passed)
			}
		}
	})
}

// fakeWindows is a ShadowWindowReader: what it answers, and each read's key,
// deadline and, for a read at a timestamp, that timestamp. readAt answers a
// read at a timestamp; nil answers it as read does.
type fakeWindows struct {
	mu     sync.Mutex
	read   func(ctx context.Context) ([]keywindow.Row, error)
	readAt func(ctx context.Context, at time.Time) ([]keywindow.Row, error)
	calls  []windowCall
}

type windowCall struct {
	keyHash  string
	deadline time.Time
	at       time.Time // zero for a strong read
}

func (f *fakeWindows) ReadKeyWindows(ctx context.Context, keyHash string) ([]keywindow.Row, error) {
	deadline, _ := ctx.Deadline()
	f.mu.Lock()
	f.calls = append(f.calls, windowCall{keyHash: keyHash, deadline: deadline})
	read := f.read
	f.mu.Unlock()
	return read(ctx)
}

func (f *fakeWindows) ReadKeyWindowsAt(ctx context.Context, keyHash string, at time.Time) ([]keywindow.Row, error) {
	deadline, _ := ctx.Deadline()
	f.mu.Lock()
	f.calls = append(f.calls, windowCall{keyHash: keyHash, deadline: deadline, at: at})
	read, readAt := f.read, f.readAt
	f.mu.Unlock()
	if readAt != nil {
		return readAt(ctx, at)
	}
	return read(ctx)
}

func (f *fakeWindows) seen() []windowCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.calls)
}

// dailyRows are a key's tr_key_limit rows for a daily limit at at: shards
// rows, the first holding used of the day and every one the limit mirrored.
func dailyRows(at time.Time, limit, used int64, shards int) []keywindow.Row {
	day, _, _ := keywindow.Floors(at)
	rows := make([]keywindow.Row, shards)
	for i := range rows {
		rows[i] = keywindow.Row{Shard: int64(i), DayUsage: spanner.NullInt64{Valid: true},
			DayStart: spanner.NullTime{Time: day, Valid: true}, DayLimit: spanner.NullInt64{Int64: limit, Valid: true}}
	}
	rows[0].DayUsage.Int64 = used
	return rows
}

// windowedDecideEdge is a decide edge over the plain answered case with its
// key's body changed by fields, the policy's mode set (absent for ""), and
// reads answered by read.
func windowedDecideEdge(t *testing.T, fields map[string]any, mode string,
	read func(context.Context) ([]keywindow.Row, error)) (*decideEdge, authorizeCase, *fakeWindows) {
	t.Helper()
	return windowedDecideEdgeOf(t, "answer:app_categories_empty", fields, mode, read)
}

// windowedDecideEdgeOf is windowedDecideEdge over the golden case named.
func windowedDecideEdgeOf(t *testing.T, name string, fields map[string]any, mode string,
	read func(context.Context) ([]keywindow.Row, error)) (*decideEdge, authorizeCase, *fakeWindows) {
	t.Helper()
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, name)
	body := keyBodyWith(t, c, fields)
	c.Key.KeyBody = &body
	h := newDecideEdge(t, f, c, nil)
	if mode != "" {
		h.policy.FastpathPilotKeyWindows = &mode
	}
	windows := &fakeWindows{read: read}
	h.edge.decider.cfg.Windows = windows
	return h, c, windows
}

// TestTheWindowCheckDecidesAnEnforcingKey (docs/design/
// fast-admission-e2-key-windows.md sections 4.2 to 4.4): under enforce the
// decide path reads the key's rows once, by its key hash, within
// WindowReadBudget, and admits only on an allowed verdict, whose 200 counts
// the read among its Spanner calls; every other verdict passes with its
// key_window.* reason before the owner is asked. Rows the cached shard count
// does not expect (the key's shards grew or shrank since) pass. An
// alert-only key, and an enforcing key under alert, are never read.
func TestTheWindowCheckDecidesAnEnforcingKey(t *testing.T) {
	enforcing := map[string]any{"limit_daily_microdollars": 1_000_000, "usage_shard_count": 2}
	failed := errors.New("synthetic read failure")
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name string
			rows func(at time.Time) ([]keywindow.Row, error)
			pass string
		}{
			{"headroom", func(at time.Time) ([]keywindow.Row, error) { return dailyRows(at, 1_000_000, 0, 2), nil }, ""},
			{"spent", func(at time.Time) ([]keywindow.Row, error) {
				return dailyRows(at, 1_000_000, 1_000_000, 2), nil
			}, keywindow.PassExceeded},
			{"mirror drifted", func(at time.Time) ([]keywindow.Row, error) { return dailyRows(at, 2_000_000, 0, 2), nil },
				keywindow.PassConfigDrift},
			{"no rows", func(time.Time) ([]keywindow.Row, error) { return nil, nil }, keywindow.PassRows},
			{"a shard missing", func(at time.Time) ([]keywindow.Row, error) {
				return dailyRows(at, 1_000_000, 0, 2)[:1], nil
			}, keywindow.PassRows},
			{"read failed", func(time.Time) ([]keywindow.Row, error) { return nil, failed }, keywindow.PassUnread},
			{"the key's shards grew", func(at time.Time) ([]keywindow.Row, error) {
				return dailyRows(at, 1_000_000, 0, 3), nil
			}, keywindow.PassRows},
		} {
			var at time.Time
			h, c, windows := windowedDecideEdge(t, enforcing, routingsnapshot.KeyWindowsEnforce,
				func(context.Context) ([]keywindow.Row, error) { return v.rows(at) })
			at = c.at()
			before := time.Now()
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			calls := windows.seen()
			if len(calls) != 1 || calls[0].keyHash != c.Facts.Key.Hash ||
				!calls[0].deadline.Equal(before.Add(WindowReadBudget)) {
				t.Errorf("%s: reads %+v", v.name, calls)
			}
			counts := h.edge.DecideCounts()
			if counts.Windows["reads"] != 1 || counts.Windows[windowOutcome(keywindow.Verdict{Pass: v.pass,
				Decided: v.pass == "", Allowed: v.pass == ""})] != 1 {
				t.Errorf("%s: window counts %v", v.name, counts.Windows)
			}
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 {
					t.Errorf("%s: %d, %d admits, passed %v; want %q", v.name, rec.Code, len(admits), counts.Passed, v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || counts.Answered != 1 ||
				!bytes.Contains(rec.Body.Bytes(), []byte(`"spanner_rpcs":3,`)) {
				t.Errorf("%s: %d, %d admits, passed %v: %s", v.name, rec.Code, len(admits), counts.Passed, rec.Body.Bytes())
			}
		}
		for _, v := range []struct {
			name   string
			fields map[string]any
			mode   string
		}{
			{"alert only, enforce", map[string]any{"limit_daily_microdollars": 5, "budget_alert_only": true},
				routingsnapshot.KeyWindowsEnforce},
			{"enforcing, alert", enforcing, routingsnapshot.KeyWindowsAlert},
			{"enforcing, absent", enforcing, ""},
		} {
			h, c, windows := windowedDecideEdge(t, v.fields, v.mode, func(context.Context) ([]keywindow.Row, error) {
				return nil, failed
			})
			h.send(t, c)
			if calls := windows.seen(); len(calls) != 0 {
				t.Errorf("%s: read %d times", v.name, len(calls))
			}
		}
	})
}

// TestTheWindowCheckIsAgainstTheEstimate (section 4.2): Python checks the
// model estimate, never the reservation the lease holds, which the output
// hold cap makes smaller. With what the day has left between the two, the
// key passes key_window.exceeded, though the reservation would fit; with the
// estimate's room it is answered (the positive control).
func TestTheWindowCheckIsAgainstTheEstimate(t *testing.T) {
	const name = "answer:estimate:hold_cap:deepseek/deepseek-v4-flash:1000+131072"
	const limit = int64(10_000_000)
	fields := map[string]any{"limit_daily_microdollars": limit}
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, name)
	body := keyBodyWith(t, c, fields)
	c.Key.KeyBody = &body
	in, _ := caseInputs(t, f, c)
	at := c.at()
	mode := routingsnapshot.KeyWindowsEnforce
	in.Policy.FastpathPilotKeyWindows = &mode
	dec := Decide(in).ForShadow()
	if dec == nil || dec.Windows == nil || dec.Reservation >= dec.Estimate {
		t.Fatalf("the case must hold a reservation below its estimate: %+v", dec)
	}
	// What the day has left: the reservation and half the way to the
	// estimate.
	left := dec.Reservation + (dec.Estimate-dec.Reservation)/2
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			left int64
			pass string
		}{
			{left, keywindow.PassExceeded},
			{dec.Estimate, ""},
		} {
			h, c, _ := windowedDecideEdgeOf(t, name, fields, routingsnapshot.KeyWindowsEnforce,
				func(context.Context) ([]keywindow.Row, error) { return dailyRows(at, limit, limit-v.left, 1), nil })
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 {
					t.Errorf("%d left: %d, %d admits, passed %v; want %q", v.left, rec.Code, len(admits), counts.Passed,
						v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || admits[0].Estimate != dec.Reservation {
				t.Errorf("%d left: %d, %d admits, passed %v", v.left, rec.Code, len(admits), counts.Passed)
			}
		}
	})
}

// TestASlowWindowReadPassesWithinItsBudget: a read that does not answer ends
// at WindowReadBudget and passes (key_window.unread), well inside the decide
// budget, without asking the owner.
func TestASlowWindowReadPassesWithinItsBudget(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	body := keyBodyWith(t, c, map[string]any{"limit_daily_microdollars": 5})
	c.Key.KeyBody = &body
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		mode := routingsnapshot.KeyWindowsEnforce
		h.policy.FastpathPilotKeyWindows = &mode
		windows := &fakeWindows{read: func(ctx context.Context) ([]keywindow.Row, error) {
			<-ctx.Done()
			return nil, ctx.Err()
		}}
		h.edge.decider.cfg.Windows = windows
		start := time.Now()
		rec := h.send(t, c)
		took := time.Since(start)
		admits, _, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || len(windows.seen()) != 1 ||
			h.edge.DecideCounts().Passed[keywindow.PassUnread] != 1 {
			t.Fatalf("%d, %d admits, passed %v", rec.Code, len(admits), h.edge.DecideCounts().Passed)
		}
		if took != WindowReadBudget {
			t.Fatalf("the pass came %v after the request, want %v", took, WindowReadBudget)
		}
		if WindowReadBudget >= DecideBudget {
			t.Fatal("the window read's budget must end inside the decide budget")
		}
		took, rec = lateIn(t, f, c, h, WindowReadBudget/2)
		if took != DecideBudget {
			t.Fatalf("a late window read: the pass came %v after the request, want %v", took, DecideBudget)
		}
		admits, _, _ = h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || len(windows.seen()) != 2 ||
			h.edge.DecideCounts().Passed[keywindow.PassUnread] != 2 {
			t.Fatalf("a late window read: %d, %d admits, passed %v", rec.Code, len(admits), h.edge.DecideCounts().Passed)
		}
	})
}

// lateIn is how long the case's request takes, and its answer, when its
// boot's read has left only so much of the decide budget.
func lateIn(t *testing.T, f authorizeFile, c authorizeCase, h *decideEdge,
	left time.Duration) (time.Duration, *httptest.ResponseRecorder) {
	t.Helper()
	b := bootsOf(t, f, c)
	b.slow = DecideBudget - left
	h.edge.cfg.Boots, h.edge.cfg.BootWait = b, DecideBudget
	clear(h.edge.boots) // So that it is read again.
	start := time.Now()
	rec := h.send(t, c)
	return time.Since(start), rec
}

// TestTheEdgesAlertKindsAreTheFiles: what the edge's Alert constants are worth is
// fastpath/testdata/edge_alert_kinds_v1.json, by which tests/test_fastpath_alerts.py
// holds that each has its policy and its entry in the runbook.
func TestTheEdgesAlertKindsAreTheFiles(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_alert_kinds_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var want []string
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	slices.Sort(want)
	kinds := checkGo(t, ".", goModule{t: t, read: map[string]*types.Package{}}).strings(t, "Alert", "")
	if got := slices.Sorted(maps.Values(kinds)); !slices.Equal(got, want) {
		t.Fatalf("the edge raises %q, and the file has %q", got, want)
	}
}

// TestUnreadChecksAreAlerted: a period in which more than 1% of the window
// reads failed, at least three of them, raises their alert once, and one in
// which the cap reads did raises theirs; fewer, or none, raise nothing, and
// neither raises the other's. A period with both raises both, each with its own
// counts, and the next one, with none, raises nothing.
func TestUnreadChecksAreAlerted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			reads, unread int64
			said          string // How many of how many the alert says, if it is raised.
		}{
			{0, 3, "3 of 3"}, // No reader: no read was made, or counted, and none was answered.
			{3, 3, "3 of 3"},
			{299, 3, "3 of 299"},
			{300, 3, ""},
			{301, 3, ""},
			{10_000, 100, ""},
			{10_000, 101, "101 of 10000"},
			{2, 2, ""},
			{100, 0, ""},
		} {
			for alert, counts := range map[string]func(*decideTally) map[string]int64{
				"edge_decide_window_unread": func(t *decideTally) map[string]int64 { return t.windows },
				"edge_decide_cap_unread":    func(t *decideTally) map[string]int64 { return t.caps },
			} {
				h, _ := baseDecide(t)
				a := &alerts{}
				h.edge.decider.cfg.Alert = a.raise
				h.edge.decider.count(func(t *decideTally) {
					counts(t)["unread"] = v.unread
					if v.reads > 0 {
						counts(t)["reads"] = v.reads
					}
				})
				h.edge.decider.flush()
				raised := a.taken()
				told := raised[alert]
				if v.said == "" && len(raised) != 0 || v.said != "" && (len(raised) != 1 || len(told) != 1 ||
					!strings.HasPrefix(told[0], "edge decide: "+v.said+" ")) {
					t.Errorf("%s, %d unread of %d: raised %q, want one of %q", alert, v.unread, v.reads, raised, v.said)
				}
				h.edge.decider.flush()
				if raised := a.taken(); len(raised) != 0 {
					t.Errorf("%s, the period after %d unread of %d: raised %v", alert, v.unread, v.reads, raised)
				}
			}
		}
		h, _ := baseDecide(t)
		a := &alerts{}
		h.edge.decider.cfg.Alert = a.raise
		h.edge.decider.count(func(t *decideTally) {
			t.windows["reads"], t.windows["unread"] = 70, 5
			t.caps["reads"], t.caps["unread"] = 40, 4
		})
		h.edge.decider.flush()
		want := map[string][]string{
			"edge_decide_window_unread": {"edge decide: 5 of 70 window checks passed unread (key_window.unread): " +
				`their read failed or ran past its deadline; the window counts: {"reads":70,"unread":5}`},
			"edge_decide_cap_unread": {"edge decide: 4 of 40 cap checks passed unread (key_cap.unread): " +
				`their read failed or ran past its deadline; the cap counts: {"reads":40,"unread":4}`},
		}
		if raised := a.taken(); !maps.EqualFunc(raised, want, slices.Equal) {
			t.Errorf("a period with both raised %q, want %q", raised, want)
		}
		h.edge.decider.flush()
		if raised := a.taken(); len(raised) != 0 {
			t.Errorf("the period after one with both raised %q", raised)
		}
	})
}

// TestLeaseRefusalsRefundPassAndCountByReason verifies that each tr_lease
// refusal outcome from the store refunds the admitted hold, passes the
// request to Python, counts under its own PassInsert* reason, and passes the
// admitted lease id through to the composed AuthorizationRow. It also checks
// that an admitted answer without a lease id refunds its hold and passes as
// owner.invalid without calling the store.
func TestLeaseRefusalsRefundPassAndCountByReason(t *testing.T) {
	for _, tc := range []struct {
		outcome store.InsertOutcome
		reason  string
	}{
		{store.LeaseMissing, PassInsertLeaseMissing},
		{store.LeaseRetired, PassInsertLeaseRetired},
		{store.AdmitFloor, PassInsertAdmitFloor},
	} {
		t.Run(tc.reason, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h, c := baseDecide(t)
				h.rows.insert = func(context.Context) store.InsertOutcome { return tc.outcome }
				rec := h.send(t, c)
				h.edge.WaitDecide()
				_, refunds, live := h.admitter.seen()
				counts := h.edge.DecideCounts()
				inserted := h.rows.inserted()
				if rec.Code != http.StatusTeapot || h.python.hits.Load() != 1 {
					t.Fatalf("code=%d python_hits=%d, want 418 and 1", rec.Code, h.python.hits.Load())
				}
				if len(inserted) != 1 || inserted[0].Authorization.LeaseID != "test-lease-0123456789a" {
					t.Fatalf("inserted=%+v, want 1 with LeaseID test-lease-0123456789a", inserted)
				}
				if len(refunds) != 1 || refunds[0].Envelope != c.Admitted.Envelope || !live[0] {
					t.Fatalf("refunds=%+v live=%v, want 1 live refund for admitted envelope", refunds, live)
				}
				if counts.Passed[tc.reason] != 1 || counts.Refunded != 1 || counts.Answered != 0 || counts.Unavailable != 0 {
					t.Fatalf("counts=%+v, want Passed[%s]=1 Refunded=1", counts, tc.reason)
				}
				if n := h.edge.decider.inflight.inFlight(lookupHashOf(c.body())); n != 0 {
					t.Fatalf("in-flight slot leaked: %d", n)
				}
			})
		})
	}

	t.Run("admitted without lease id refunds and passes owner.invalid", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, c := baseDecide(t)
			eol := endOfLifeOf(t, c)
			h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
				return frontdoor.Authorized{Status: frontdoor.Admitted, Envelope: c.Admitted.Envelope, EndOfLife: eol}
			}
			rec := h.send(t, c)
			h.edge.WaitDecide()
			_, refunds, live := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if rec.Code != http.StatusTeapot || h.python.hits.Load() != 1 || len(h.rows.inserted()) != 0 {
				t.Fatalf("code=%d python=%d inserts=%d, want 418, 1, 0", rec.Code, h.python.hits.Load(), len(h.rows.inserted()))
			}
			if len(refunds) != 1 || refunds[0].Envelope != c.Admitted.Envelope || !live[0] ||
				counts.Passed[PassOwnerInvalid] != 1 || counts.Refunded != 1 {
				t.Fatalf("refunds=%+v live=%v counts=%+v", refunds, live, counts)
			}
		})
	})
}
