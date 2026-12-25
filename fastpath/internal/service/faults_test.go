package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/pubsub/v2/pstest"
	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/emptypb"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

const (
	faultSettleTopic = "projects/spike/topics/settle-log"
	faultRecordTopic = "projects/spike/topics/records"
)

// faultCluster runs two admission nodes and an auditor member over one Spanner
// client and one Pub/Sub client. Used by all three service fault tests.
type faultCluster struct {
	a, b        net.Listener
	auditorAddr string
	stops       map[net.Listener]func()
	stopAuditor func()
	gw          frontdoor.Gateway
	alerts      func() []string
}

func startFaultCluster(t *testing.T, db *spanner.Client, ps *pubsub.Client,
	a, b net.Listener, setNode func(isOwner bool, cfg *Config), setAuditor func(cfg *Config)) faultCluster {
	t.Helper()
	var alertMu sync.Mutex
	var alerts []string
	onAlert := func(subject, what string) {
		alertMu.Lock()
		alerts = append(alerts, what+": "+subject)
		alertMu.Unlock()
	}
	stops := map[net.Listener]func(){}
	startNode := func(ln net.Listener) Config {
		cfg := config(ln)
		cfg.Auditor = false
		cfg.Alert = onAlert
		if setNode != nil {
			setNode(ln == b, &cfg)
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
		return cfg
	}
	// Start owner b and wait for its ring row before starting a so a's first
	// ring read already sees b and never grants a stray lease for b's shard.
	bCfg := startNode(b)
	ringReader, err := store.New(db, bCfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, time.Minute, "owner b joined ring", func() (bool, error) {
		members, _, err := ringReader.Members(context.Background())
		if err != nil {
			return false, err
		}
		for _, m := range members {
			if m.Address == b.Addr().String() && m.Live {
				return true, nil
			}
		}
		return false, nil
	})
	startNode(a)
	member := config(a)
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	member.Alert = onAlert
	if setAuditor != nil {
		setAuditor(&member)
	}
	stopAuditor := start(t, member, Clients{Spanner: db, PubSub: ps})
	return faultCluster{
		a: a, b: b,
		auditorAddr: member.Address,
		stops:       stops,
		stopAuditor: stopAuditor,
		gw:          frontdoor.Gateway{Client: &http.Client{Timeout: 5 * time.Minute}, Base: "http://" + a.Addr().String()},
		alerts: func() []string {
			alertMu.Lock()
			defer alertMu.Unlock()
			return slices.Clone(alerts)
		},
	}
}

// longFaultTimeouts lengthens every production wait and deadline on cfg to
// minutes so wall-clock jitter only ends a hang and never decides a test.
func longFaultTimeouts(cfg *Config) {
	const far = 5 * time.Minute
	cfg.SettleHedge = far
	cfg.Store.LiveFor = 10 * time.Minute
	cfg.Store.Window = 24 * time.Hour
	cfg.Store.Skew = time.Minute
	cfg.Store.PublishDeadline = 10 * time.Minute
	cfg.Store.Grace = 30 * time.Minute
	cfg.Store.MaxLife = 24 * time.Hour
	cfg.Switch = far
	cfg.SwitchAttempt = 0
	cfg.Ring = time.Second
	cfg.Owner.AnswerWait = far
	cfg.Owner.HeartbeatEvery = far
	cfg.Owner.RenewEvery = 200 * time.Millisecond
	cfg.Owner.TopUps.IdleAfter = 24 * time.Hour
	cfg.Owner.TopUps.MaxLife = 24 * time.Hour
	cfg.FrontDoor.OwnerWait = far
	cfg.FrontDoor.PeerWait = far
	cfg.FrontDoor.PublishWait = far
	cfg.FrontDoor.PublishMax = far
	cfg.FrontDoor.AppendWithin = far
	cfg.FrontDoor.AnswerWithin = 5 * far
	cfg.FrontDoor.RevokeAfter = 10 * time.Minute
	cfg.FrontDoor.WithdrawWithin = 10 * time.Minute
	cfg.Runtime.CommitEvery = 50 * time.Millisecond
	cfg.Runtime.Wait = far
	cfg.Ticker.Every = 100 * time.Millisecond
	cfg.Ticker.Wait = far
	cfg.Pending.Every = 100 * time.Millisecond
	cfg.Pending.Wait = far
	cfg.HandOff = far
	cfg.Stopping = far
	cfg.startDeadline = time.Minute
}

// settledSpec holds the expected persisted books, records, and outcome fields
// for one settled request.
type settledSpec struct {
	auth   string
	charge int64
	digest [sha256.Size]byte
	boot   []byte
	full   []byte
}

func makeFullRecord(t *testing.T, name string, boot []byte, charge int64) ([]byte, [sha256.Size]byte) {
	t.Helper()
	full, err := json.Marshal(struct {
		Request string `json:"request"`
		Boot    []byte `json:"boot"`
		Charge  int64  `json:"charge"`
	}{Request: name, Boot: boot, Charge: charge})
	if err != nil {
		t.Fatalf("encode full record of %s: %v", name, err)
	}
	return full, sha256.Sum256(full)
}

// checkLeaseBooksWhole verifies that every expected request won once with its
// charge and digest, every pack finished its work, every generation and
// activity record carries the expected digest, boot binding, and body, every
// staged record was dropped, nothing was quarantined, no holds remain, and the
// lease and credit rows match the expected numbers.
func checkLeaseBooksWhole(t *testing.T, ctx context.Context, db *spanner.Client, s *store.Store,
	ws string, ref store.LeaseRef, initialCredits int64, wantSpecs []settledSpec) {
	t.Helper()
	wantByAuth := make(map[string]settledSpec, len(wantSpecs))
	var totalCharge int64
	stagedKeys := make([]store.StagedKey, 0, len(wantSpecs))
	for _, spec := range wantSpecs {
		wantByAuth[spec.auth] = spec
		totalCharge += spec.charge
		stagedKeys = append(stagedKeys, store.StagedKey{AuthorizationID: spec.auth, Digest: spec.digest[:]})
	}
	for _, spec := range wantSpecs {
		d, err := s.Disposition(ctx, spec.auth)
		if err != nil {
			t.Fatalf("disposition of %s: %v", spec.auth, err)
		}
		if d.Outcome != "settled" || !d.Cost.Valid || d.Cost.Int64 != spec.charge || !bytes.Equal(d.Digest, spec.digest[:]) {
			t.Fatalf("disposition of %s = %+v, want settled at %d with expected digest", spec.auth, d, spec.charge)
		}
		wd, err := s.WrittenDisposition(ctx, spec.auth)
		if err != nil {
			t.Fatalf("written disposition of %s: %v", spec.auth, err)
		}
		if wd.From != "record" || wd.Outcome != "settled" || !wd.Cost.Valid || wd.Cost.Int64 != spec.charge ||
			!bytes.Equal(wd.Digest, spec.digest[:]) {
			t.Fatalf("written disposition of %s = %+v, want from record settled at %d with expected digest",
				spec.auth, wd, spec.charge)
		}
	}
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil {
		t.Fatalf("load winners of %v: %v", ref, err)
	}
	seen := map[string]int{}
	for _, p := range packs {
		if len(p.Winners) > 0 && !p.WorkDoneAt.Valid {
			t.Fatalf("pack %d of %v has pending work", p.CommitVersion, ref)
		}
		for _, w := range p.Winners {
			seen[w.AuthorizationID]++
			want, ok := wantByAuth[w.AuthorizationID]
			if !ok {
				t.Fatalf("unexpected winner %+v in pack %d", w, p.CommitVersion)
			}
			digest, _, _, err := store.SettleWork(w.Work)
			if err != nil {
				t.Fatalf("decode settle work of %s in pack %d: %v", w.AuthorizationID, p.CommitVersion, err)
			}
			if w.Kind != "settle" || w.Charge != want.charge || !bytes.Equal(digest, want.digest[:]) {
				t.Fatalf("winner %s in pack %d = (%s, %d, %x), want (settle, %d, %x)",
					w.AuthorizationID, p.CommitVersion, w.Kind, w.Charge, digest, want.charge, want.digest)
			}
		}
	}
	if len(seen) != len(wantSpecs) {
		t.Fatalf("saw %d distinct winners, want %d: %v", len(seen), len(wantSpecs), seen)
	}
	for auth, n := range seen {
		if n != 1 {
			t.Fatalf("authorization %s won %d times, want 1", auth, n)
		}
	}

	gotRecords := map[string]map[string]int{}
	totalRecordRows := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT authorization_id, kind, lease_id, outcome, cost, winner_digest, boot_binding, body
		        FROM tr_lease_record WHERE workspace_id = @w`,
		Params: map[string]any{"w": ws},
	}).Do(func(row *spanner.Row) error {
		var auth, kind, leaseID, outcome string
		var cost spanner.NullInt64
		var digest, boot, body []byte
		if err := row.Columns(&auth, &kind, &leaseID, &outcome, &cost, &digest, &boot, &body); err != nil {
			return err
		}
		totalRecordRows++
		want, ok := wantByAuth[auth]
		if !ok {
			return fmt.Errorf("unexpected tr_lease_record row for %s (%s)", auth, kind)
		}
		if kind != "generation" && kind != "activity" {
			return fmt.Errorf("tr_lease_record for %s has unexpected kind %q", auth, kind)
		}
		if leaseID != ref.LeaseID || outcome != "settled" || !cost.Valid || cost.Int64 != want.charge {
			return fmt.Errorf("tr_lease_record (%s, %s) = (lease=%s, outcome=%s, cost=%+v), want (lease=%s, settled, %d)",
				auth, kind, leaseID, outcome, cost, ref.LeaseID, want.charge)
		}
		if !bytes.Equal(digest, want.digest[:]) {
			return fmt.Errorf("tr_lease_record (%s, %s) digest = %x, want %x", auth, kind, digest, want.digest)
		}
		if !bytes.Equal(boot, want.boot) {
			return fmt.Errorf("tr_lease_record (%s, %s) boot_binding = %q, want %q", auth, kind, boot, want.boot)
		}
		if !bytes.Equal(body, want.full) {
			return fmt.Errorf("tr_lease_record (%s, %s) body = %s, want %s", auth, kind, body, want.full)
		}
		if gotRecords[auth] == nil {
			gotRecords[auth] = map[string]int{}
		}
		gotRecords[auth][kind]++
		return nil
	}); err != nil {
		t.Fatalf("verify tr_lease_record: %v", err)
	}
	if totalRecordRows != 2*len(wantSpecs) {
		t.Fatalf("tr_lease_record row count = %d, want %d", totalRecordRows, 2*len(wantSpecs))
	}
	for _, spec := range wantSpecs {
		kinds := gotRecords[spec.auth]
		if len(kinds) != 2 || kinds["generation"] != 1 || kinds["activity"] != 1 {
			t.Fatalf("tr_lease_record kinds for %s = %v, want generation=1 and activity=1", spec.auth, kinds)
		}
	}

	loaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatalf("load lease %v: %v", ref, err)
	}
	if len(loaded.Holds) != 0 {
		t.Fatalf("open holds remaining on %v: %+v", ref, loaded.Holds)
	}
	lease := loaded.Lease
	wantAlloc := lease.Granted + lease.ShortfallTotal + lease.DoorRaised - lease.Returned
	if lease.Consumed != totalCharge || lease.FaultUsage != 0 || lease.AuditFaultSeq.Valid ||
		lease.GapSeq.Valid || lease.Allocation != wantAlloc {
		t.Fatalf("lease books not whole: %+v, want consumed %d allocation %d with no fault or gap",
			lease, totalCharge, wantAlloc)
	}

	type creditRow struct {
		shard, totalCredits, totalUsage, reserved int64
		inDebt                                    bool
	}
	var creditRows []creditRow
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT shard, total_credits, total_usage, reserved, COALESCE(in_debt, FALSE)
		        FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": ws},
	}).Do(func(row *spanner.Row) error {
		var c creditRow
		if err := row.Columns(&c.shard, &c.totalCredits, &c.totalUsage, &c.reserved, &c.inDebt); err != nil {
			return err
		}
		creditRows = append(creditRows, c)
		return nil
	}); err != nil {
		t.Fatalf("query tr_credit_balance: %v", err)
	}
	wantReserved := lease.Allocation - lease.Consumed
	if lease.State == "closed" {
		wantReserved = 0
	}
	if len(creditRows) != 1 || creditRows[0].shard != 0 || creditRows[0].totalCredits != initialCredits ||
		creditRows[0].totalUsage != totalCharge || creditRows[0].reserved != wantReserved || creditRows[0].inDebt {
		t.Fatalf("tr_credit_balance = %+v, want shard=0 total_credits=%d total_usage=%d reserved=%d in_debt=false",
			creditRows, initialCredits, totalCharge, wantReserved)
	}

	staged, err := s.ReadStagedBatch(ctx, stagedKeys...)
	if err != nil {
		t.Fatalf("read staged batch: %v", err)
	}
	if len(staged) != 0 {
		t.Fatalf("staged records still present after packs finished: %d rows", len(staged))
	}

	var quarantined int64
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL:    "SELECT COUNT(*) FROM tr_lease_quarantine WHERE workspace_id = @w",
		Params: map[string]any{"w": ws},
	}).Do(func(row *spanner.Row) error { return row.Column(0, &quarantined) }); err != nil {
		t.Fatalf("query tr_lease_quarantine: %v", err)
	}
	if quarantined != 0 {
		t.Fatalf("tr_lease_quarantine row count = %d, want 0", quarantined)
	}

	for _, check := range []struct {
		name string
		fn   func(context.Context, string) ([]string, error)
	}{
		{"CheckIdentity", s.CheckIdentity},
		{"CheckBookedUsage", s.CheckBookedUsage},
		{"CheckWinners", s.CheckWinners},
		{"CheckHolds", s.CheckHolds},
	} {
		problems, err := check.fn(ctx, ws)
		if err != nil {
			t.Fatalf("%s: %v", check.name, err)
		}
		if len(problems) > 0 {
			t.Fatalf("%s reported problems: %v", check.name, problems)
		}
	}
	booked, err := s.Booked(ctx, ws)
	if err != nil {
		t.Fatalf("booked usage of %s: %v", ws, err)
	}
	if booked != totalCharge {
		t.Fatalf("workspace %s booked %d, want %d", ws, booked, totalCharge)
	}
}

// checkOutcomePublications verifies that every settled request published its
// OutcomeRecord to the record topic once with matching outcome, cost, digest,
// and boot binding.
func checkOutcomePublications(t *testing.T, srv *pstest.Server, wantSpecs []settledSpec) {
	t.Helper()
	wantByAuth := make(map[string]settledSpec, len(wantSpecs))
	for _, spec := range wantSpecs {
		wantByAuth[spec.auth] = spec
	}
	counts := map[string]int{}
	for _, m := range srv.Messages() {
		if m.Topic != faultRecordTopic || m.Attributes[settlelog.KindAttr] != settlelog.Outcome {
			continue
		}
		var out auditor.OutcomeRecord
		if err := json.Unmarshal(m.Data, &out); err != nil {
			t.Fatalf("decode outcome message %s: %v", m.ID, err)
		}
		want, ok := wantByAuth[out.Auth]
		if !ok {
			t.Fatalf("unexpected outcome publication for %q: %+v", out.Auth, out)
		}
		if out.V != 1 || out.Outcome != "settled" || out.Cost != want.charge ||
			!bytes.Equal(out.Digest, want.digest[:]) || !bytes.Equal(out.Boot, want.boot) {
			t.Fatalf("outcome publication for %s = %+v, want settled cost=%d digest=%x boot=%q",
				out.Auth, out, want.charge, want.digest, want.boot)
		}
		counts[out.Auth]++
	}
	for _, spec := range wantSpecs {
		if counts[spec.auth] != 1 {
			t.Fatalf("outcome publication count for %s = %d, want 1", spec.auth, counts[spec.auth])
		}
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

// ownerTerminalInterceptor wraps a front door's HTTP transport to remote
// owners so a test can hold /owner/terminal calls while observing the settle
// log and then answer them with DeadlineExceeded on command instead of relying
// on a short real OwnerWait.
type ownerTerminalInterceptor struct {
	mu     sync.Mutex
	armed  bool
	failCh chan struct{}
}

func newOwnerTerminalInterceptor() *ownerTerminalInterceptor {
	return &ownerTerminalInterceptor{}
}

func (o *ownerTerminalInterceptor) arm() {
	o.mu.Lock()
	o.armed = true
	o.failCh = make(chan struct{})
	o.mu.Unlock()
}

func (o *ownerTerminalInterceptor) timeoutAll() {
	o.mu.Lock()
	if o.armed && o.failCh != nil {
		select {
		case <-o.failCh:
		default:
			close(o.failCh)
		}
	}
	o.mu.Unlock()
}

func (o *ownerTerminalInterceptor) release() {
	o.mu.Lock()
	if o.armed && o.failCh != nil {
		select {
		case <-o.failCh:
		default:
			close(o.failCh)
		}
	}
	o.armed = false
	o.failCh = nil
	o.mu.Unlock()
}

func (o *ownerTerminalInterceptor) wrap(base http.RoundTripper) http.RoundTripper {
	return roundTripFunc(func(req *http.Request) (*http.Response, error) {
		if req.URL.Path != "/owner/terminal" {
			return base.RoundTrip(req)
		}
		o.mu.Lock()
		armed, failCh := o.armed, o.failCh
		o.mu.Unlock()
		if !armed {
			return base.RoundTrip(req)
		}
		cctx, cancel := context.WithCancel(req.Context())
		type result struct {
			resp *http.Response
			err  error
		}
		done := make(chan result, 1)
		go func() {
			resp, err := base.RoundTrip(req.Clone(cctx))
			done <- result{resp: resp, err: err}
		}()
		select {
		case res := <-done:
			cancel()
			return res.resp, res.err
		case <-failCh:
			cancel()
			res := <-done
			if res.resp != nil {
				_ = res.resp.Body.Close()
			}
			return nil, context.DeadlineExceeded
		}
	})
}

type gateState int

const (
	gateOpen gateState = iota
	gateHolding
	gateReleasing
)

type authSeqKey struct {
	auth string
	seq  int64
}

type heldBatch struct {
	failCh chan struct{}
	active int
	failed bool
	seqs   []authSeqKey
}

// settleLogGate intercepts Pub/Sub Publish calls for faultSettleTopic alone,
// leaving faultRecordTopic untouched. While held, batches containing tested
// settles wait until a concurrent hedge arrives for the same batch, then
// answer DeadlineExceeded so publish failure does not depend on a real
// wall-clock deadline. Releasing synchronizes with every intercepted call so
// no timed-out publish is dropped before replay.
type settleLogGate struct {
	direct pubsubpb.PublisherClient

	mu                   sync.Mutex
	cond                 *sync.Cond
	state                gateState
	deliver              bool
	unblock              chan struct{}
	replayed             chan struct{}
	stateCh              chan struct{}
	holdingCalls         int
	wantAuths            map[string]bool
	activeBatches        map[string]*heldBatch
	hedgedAuths          map[string]bool
	timedOutAuths        map[string]bool
	finishedTimedOutSeqs map[authSeqKey]bool
	republished          bool
	timedOut             []*pubsubpb.PublishRequest
}

func newSettleLogGate(direct pubsubpb.PublisherClient) *settleLogGate {
	g := &settleLogGate{
		direct:               direct,
		unblock:              make(chan struct{}),
		replayed:             make(chan struct{}),
		stateCh:              make(chan struct{}, 1),
		activeBatches:        map[string]*heldBatch{},
		hedgedAuths:          map[string]bool{},
		timedOutAuths:        map[string]bool{},
		finishedTimedOutSeqs: map[authSeqKey]bool{},
	}
	g.cond = sync.NewCond(&g.mu)
	return g
}

func (g *settleLogGate) notifyState() {
	select {
	case g.stateCh <- struct{}{}:
	default:
	}
}

func (g *settleLogGate) hold(wantAuths map[string]bool) {
	g.mu.Lock()
	g.state = gateHolding
	g.wantAuths = wantAuths
	g.mu.Unlock()
}

// waitForSettles waits until every authorization in wantAuths has been
// observed in a concurrent hedge attempt, answered DeadlineExceeded, and the
// owner's flusher has begun republishing after marking the lease failed.
func (g *settleLogGate) waitForSettles(t *testing.T, wantAuths map[string]bool) {
	t.Helper()
	deadline := time.After(40 * time.Second)
	for {
		g.mu.Lock()
		ready := g.republished
		if ready {
			for auth := range wantAuths {
				if !g.hedgedAuths[auth] || !g.timedOutAuths[auth] {
					ready = false
					break
				}
			}
		}
		g.mu.Unlock()
		if ready {
			return
		}
		select {
		case <-g.stateCh:
		case <-deadline:
			g.mu.Lock()
			defer g.mu.Unlock()
			t.Fatalf("tested settles did not all hedge, time out, and republish: hedged=%v timedOut=%v republished=%v",
				g.hedgedAuths, g.timedOutAuths, g.republished)
		}
	}
}

// letGo releases held publishes after every in-flight intercepted call leaves
// the holding phase. When deliver is true, every timed-out publish is sent
// directly to pstest in arrival order before unblocking waiting and future
// calls, returning their message IDs so the caller can verify consumption.
func (g *settleLogGate) letGo(t *testing.T, deliver bool) []string {
	t.Helper()
	g.mu.Lock()
	if g.state != gateHolding {
		g.mu.Unlock()
		return nil
	}
	g.state = gateReleasing
	g.deliver = deliver
	close(g.unblock)
	for g.holdingCalls > 0 {
		g.cond.Wait()
	}
	saved := g.timedOut
	g.timedOut = nil
	g.mu.Unlock()

	var replayedIDs []string
	if deliver {
		for _, req := range saved {
			resp, err := g.direct.Publish(context.Background(), req)
			if err != nil {
				t.Fatalf("delivering held settle-log publish: %v", err)
			}
			replayedIDs = append(replayedIDs, resp.GetMessageIds()...)
		}
	}
	g.mu.Lock()
	g.state = gateOpen
	close(g.replayed)
	g.mu.Unlock()
	return replayedIDs
}

func (g *settleLogGate) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	pub, ok := req.(*pubsubpb.PublishRequest)
	if !ok || pub.GetTopic() != faultSettleTopic {
		return invoker(ctx, method, req, reply, cc, opts...)
	}

	g.mu.Lock()
	switch g.state {
	case gateOpen:
		g.mu.Unlock()
		return invoker(ctx, method, req, reply, cc, opts...)
	case gateReleasing:
		replayed := g.replayed
		g.mu.Unlock()
		select {
		case <-replayed:
			return invoker(ctx, method, req, reply, cc, opts...)
		case <-ctx.Done():
			return status.FromContextError(ctx.Err()).Err()
		}
	}
	g.holdingCalls++
	wantAuths := g.wantAuths
	g.mu.Unlock()

	var settleSeqs []authSeqKey
	var batchParts []string
	for _, msg := range pub.GetMessages() {
		r, err := record.Decode(msg.GetData())
		if err != nil {
			continue
		}
		batchParts = append(batchParts, fmt.Sprintf("%s:%d", r.Lease, r.Seq))
		if r.Kind == record.Settle && wantAuths[r.Auth] {
			settleSeqs = append(settleSeqs, authSeqKey{auth: r.Auth, seq: r.Seq})
		}
	}
	batchKey := strings.Join(batchParts, ",")

	g.mu.Lock()
	// Non-settle batches (such as renewal checkpoints) fail immediately so they
	// never block a tested settle queued behind them and never signal settle
	// timeout or hedge completion.
	if len(settleSeqs) == 0 {
		g.timedOut = append(g.timedOut, proto.Clone(pub).(*pubsubpb.PublishRequest))
		g.holdingCalls--
		g.cond.Broadcast()
		g.mu.Unlock()
		return status.Error(codes.DeadlineExceeded, "settle log publish deadline exceeded")
	}

	for _, k := range settleSeqs {
		if g.finishedTimedOutSeqs[k] {
			g.republished = true
			g.notifyState()
			break
		}
	}

	b := g.activeBatches[batchKey]
	if b == nil {
		b = &heldBatch{failCh: make(chan struct{}), seqs: settleSeqs}
		g.activeBatches[batchKey] = b
	}
	b.active++
	if b.failed {
		b.active--
		if b.active == 0 {
			delete(g.activeBatches, batchKey)
			for _, k := range b.seqs {
				g.finishedTimedOutSeqs[k] = true
			}
		}
		g.holdingCalls--
		g.cond.Broadcast()
		g.mu.Unlock()
		return status.Error(codes.DeadlineExceeded, "settle log publish deadline exceeded")
	}
	if b.active >= 2 {
		for _, k := range b.seqs {
			g.hedgedAuths[k.auth] = true
			g.timedOutAuths[k.auth] = true
		}
		b.failed = true
		g.timedOut = append(g.timedOut, proto.Clone(pub).(*pubsubpb.PublishRequest))
		close(b.failCh)
		g.notifyState()
	}
	failCh := b.failCh
	unblock := g.unblock
	g.mu.Unlock()

	select {
	case <-failCh:
		g.mu.Lock()
		b.active--
		if b.active == 0 {
			delete(g.activeBatches, batchKey)
			for _, k := range b.seqs {
				g.finishedTimedOutSeqs[k] = true
			}
		}
		g.holdingCalls--
		g.cond.Broadcast()
		g.notifyState()
		g.mu.Unlock()
		return status.Error(codes.DeadlineExceeded, "settle log publish deadline exceeded")
	case <-unblock:
		g.mu.Lock()
		alreadyFailed := b.failed
		b.active--
		if b.active == 0 {
			delete(g.activeBatches, batchKey)
		}
		deliver := g.deliver
		replayed := g.replayed
		g.holdingCalls--
		g.cond.Broadcast()
		g.mu.Unlock()
		if alreadyFailed {
			return status.Error(codes.DeadlineExceeded, "settle log publish deadline exceeded")
		}
		select {
		case <-replayed:
			if !deliver {
				return status.Error(codes.Unavailable, "settle log publish failed while held")
			}
			return invoker(ctx, method, req, reply, cc, opts...)
		case <-ctx.Done():
			return status.FromContextError(ctx.Err()).Err()
		}
	case <-ctx.Done():
		g.mu.Lock()
		if !b.failed {
			g.timedOut = append(g.timedOut, proto.Clone(pub).(*pubsubpb.PublishRequest))
		}
		b.active--
		if b.active == 0 {
			delete(g.activeBatches, batchKey)
		}
		g.holdingCalls--
		g.cond.Broadcast()
		g.mu.Unlock()
		return status.FromContextError(ctx.Err()).Err()
	}
}

// TestSettleLogHeldPastPublishDeadline holds Pub/Sub Publish calls to the
// settle log past PublishDeadline while leaving the record topic open.
// Front-door settles must fall back to the drain log (verified before release)
// or return an explicit retryable refusal, never answering Won while the log is
// held; after release and retry, every request wins once, every delayed
// delivery drains, and all books and records match expected typed values.
func TestSettleLogHeldPastPublishDeadline(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	const initialCredits int64 = 100_000
	boot := []byte("boot")
	for _, deliverHeld := range []bool{true, false} {
		name := "held_publishes_fail"
		if deliverHeld {
			name = "held_publishes_reach_topic"
		}
		t.Run(name, func(t *testing.T) {
			endsWithinAMinute(t)
			ctx := context.Background()
			db, err := emulator.Database(ctx, storetest.UniqueID("slhold")[:20], nil)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(db.Close)

			srv := pstest.NewServer()
			t.Cleanup(func() { _ = srv.Close() })
			directConn, err := grpc.NewClient(srv.Addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = directConn.Close() })
			gate := newSettleLogGate(pubsubpb.NewPublisherClient(directConn))

			conn, err := grpc.NewClient(srv.Addr,
				grpc.WithTransportCredentials(insecure.NewCredentials()),
				grpc.WithChainUnaryInterceptor(gate.unary))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = conn.Close() })
			ps, err := pubsub.NewClient(ctx, "spike", option.WithGRPCConn(conn))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = ps.Close() })
			// Disable gax retries on Publish so injected DeadlineExceeded
			// reaches settlelog immediately rather than sleeping in client
			// retry backoff against the lengthened PublishDeadline.
			ps.TopicAdminClient.CallOptions.Publish = nil

			for _, x := range []struct {
				topic, sub string
				ordered    bool
			}{{"settle-log", "auditor", true}, {"records", "stager", false}} {
				topic := "projects/spike/topics/" + x.topic
				if _, err := ps.TopicAdminClient.CreateTopic(ctx, &pubsubpb.Topic{Name: topic}); err != nil {
					t.Fatal(err)
				}
				if _, err := ps.SubscriptionAdminClient.CreateSubscription(ctx, &pubsubpb.Subscription{
					Name: "projects/spike/subscriptions/" + x.sub, Topic: topic,
					EnableMessageOrdering: x.ordered, AckDeadlineSeconds: 10,
				}); err != nil {
					t.Fatal(err)
				}
			}

			a, b := listen(t), listen(t)
			ws := ownedBy(t, db, b, a, b)
			ownerGate := newOwnerTerminalInterceptor()

			tune := func(cfg *Config) {
				longFaultTimeouts(cfg)
				// Keep a short hedge interval while held calls wait for the
				// hedge explicitly; non-held calls are never harmed by hedging.
				cfg.SettleHedge = 25 * time.Millisecond
			}
			cluster := startFaultCluster(t, db, ps, a, b,
				func(isOwner bool, cfg *Config) {
					tune(cfg)
					if !isOwner {
						cfg.ownerTransport = ownerGate.wrap
					}
				},
				func(cfg *Config) { tune(cfg) })
			// Registered after startFaultCluster so LIFO cleanup releases any
			// held calls before node shutdown hands off leases.
			t.Cleanup(func() {
				ownerGate.release()
				gate.letGo(t, false)
			})

			type reqSpec struct {
				name     string
				stream   bool
				stayOpen bool
				charge   int64
				hbRun    int64
				sealed   string
				env      frontdoor.Envelope
				full     []byte
				money    []byte
				digest   [sha256.Size]byte
			}
			specs := []reqSpec{
				{name: "r1", stream: false, charge: 30},
				{name: "r2", stream: false, charge: 55},
				{name: "s1", stream: true, charge: 35, hbRun: 25},
				{name: "s2", stream: true, charge: 60, hbRun: 25},
				{name: "s3", stream: true, stayOpen: true, charge: 45, hbRun: 20},
			}
			for i := range specs {
				spec := &specs[i]
				eventually(t, time.Minute, "admission of "+spec.name, func() (bool, error) {
					got, err := cluster.gw.Authorize(ctx, frontdoor.AuthorizeOf{
						Workspace: ws, Request: spec.name, Estimate: 40,
						Stream: spec.stream, Boot: boot,
					})
					if err != nil || got.Status != frontdoor.Admitted {
						return false, nil
					}
					e, err := frontdoor.Open(key, got.Envelope)
					if err != nil || e.Owner != b.Addr().String() {
						return false, err
					}
					spec.sealed, spec.env = got.Envelope, e
					return true, nil
				})
				if spec.stream {
					hash := sha256.Sum256([]byte(spec.name + "/1"))
					basis, _ := json.Marshal(struct {
						Request string `json:"request"`
						Boot    []byte `json:"boot"`
					}{Request: spec.name, Boot: boot})
					ans, err := cluster.gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
						Envelope: spec.sealed, GatewaySeq: 1, Hash: hash[:],
						Usage: 10, Running: spec.hbRun, Basis: basis,
					})
					if err != nil || ans.Status != frontdoor.Accepted {
						t.Fatalf("heartbeat of %s: %+v %v", spec.name, ans, err)
					}
				}
				spec.full, spec.digest = makeFullRecord(t, spec.name, boot, spec.charge)
				spec.money = []byte(fmt.Sprintf(`{"cost":%d}`, spec.charge))
			}

			ref := store.LeaseRef{Workspace: ws, LeaseID: specs[0].env.Lease}
			for _, spec := range specs {
				if spec.env.Lease != ref.LeaseID {
					t.Fatalf("request %s admitted on lease %s, want %s", spec.name, spec.env.Lease, ref.LeaseID)
				}
			}
			cfg := config(a)
			tune(&cfg)
			s, err := store.New(db, cfg.Store)
			if err != nil {
				t.Fatal(err)
			}

			// Wait until all three stream heartbeats commit in tr_lease_hold
			// so the settle log is proven healthy before holding it.
			wantHoldRun := map[string]int64{}
			for _, spec := range specs {
				if spec.stream {
					wantHoldRun[spec.env.Auth] = spec.hbRun
				}
			}
			eventually(t, time.Minute, "stream heartbeats committed before hold", func() (bool, error) {
				loaded, err := s.Load(ctx, ref)
				if err != nil || len(loaded.Holds) != len(wantHoldRun) {
					return false, err
				}
				for _, h := range loaded.Holds {
					wantRun, ok := wantHoldRun[h.AuthorizationID]
					if !ok || h.Estimate != 40 || !h.SnapshotSeq.Valid || h.SnapshotSeq.Int64 != 1 ||
						!h.RunningCharge.Valid || h.RunningCharge.Int64 != wantRun {
						return false, nil
					}
				}
				return true, nil
			})

			// Hold every publish to the settle log from this point on.
			var heldSpecs []reqSpec
			var openStream reqSpec
			wantHeldAuths := map[string]bool{}
			for _, spec := range specs {
				if spec.stayOpen {
					openStream = spec
					continue
				}
				heldSpecs = append(heldSpecs, spec)
				wantHeldAuths[spec.env.Auth] = true
			}
			gate.hold(wantHeldAuths)
			ownerGate.arm()

			// Send all four settles concurrently while the settle log is held.
			type settleOutcome struct {
				spec reqSpec
				ans  frontdoor.TerminalAnswer
				err  error
			}
			outcomes := make([]settleOutcome, len(heldSpecs))
			var wg sync.WaitGroup
			for i, spec := range heldSpecs {
				wg.Add(1)
				go func(idx int, sp reqSpec) {
					defer wg.Done()
					ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
						Envelope: sp.sealed, Charge: sp.charge, Full: sp.full, Money: sp.money,
					})
					outcomes[idx] = settleOutcome{spec: sp, ans: ans, err: err}
				}(i, spec)
			}

			// Wait until every tested settle has been hedged concurrently,
			// answered DeadlineExceeded, and republished by the owner's flusher.
			gate.waitForSettles(t, wantHeldAuths)

			// Trigger DeadlineExceeded on node a's in-flight /owner/terminal
			// calls so a falls back to the drain log deterministically.
			ownerGate.timeoutAll()
			wg.Wait()

			var recorded []reqSpec
			var toRetry []reqSpec
			for _, res := range outcomes {
				if res.err != nil {
					t.Fatalf("settle of %s returned client error while settle log was held: %v", res.spec.name, res.err)
				}
				switch res.ans.Status {
				case frontdoor.Recorded:
					recorded = append(recorded, res.spec)
				case frontdoor.Retry, frontdoor.Failed:
					toRetry = append(toRetry, res.spec)
				case frontdoor.Won:
					t.Fatalf("settle of %s answered Won while settle log was held: %+v", res.spec.name, res.ans)
				default:
					t.Fatalf("settle of %s answered unexpected status %s: %+v", res.spec.name, res.ans.Status, res.ans)
				}
			}
			if len(recorded) != len(heldSpecs) {
				t.Fatalf("recorded count = %d, want %d (toRetry=%d)", len(recorded), len(heldSpecs), len(toRetry))
			}

			// Before releasing the gate, verify every Recorded terminal has
			// durable drain-log evidence in tr_lease_drain with exact values.
			for _, spec := range recorded {
				rows, _, err := s.ReadHoldDrainRows(ctx, ref, spec.env.Auth)
				if err != nil {
					t.Fatalf("read drain rows for %s before release: %v", spec.name, err)
				}
				if len(rows) != 1 {
					t.Fatalf("drain row count for %s = %d, want 1", spec.name, len(rows))
				}
				wantRaise := max(int64(0), spec.charge-40)
				r := rows[0]
				if r.AuthorizationID != spec.env.Auth || r.Kind != "settle" || r.Charge != spec.charge ||
					r.Estimate != 40 || r.DoorRaise != wantRaise || !bytes.Equal(r.Digest, spec.digest[:]) ||
					!bytes.Equal(r.Money, spec.money) || r.Cause != "unreachable" {
					t.Fatalf("drain row for %s = %+v, want settle charge=%d est=40 raise=%d cause=unreachable",
						spec.name, r, spec.charge, wantRaise)
				}
			}

			// While the settle log stays held and failing, the open stream's
			// heartbeat must receive an explicit Retry refusal, not a client error.
			hb2Hash := sha256.Sum256([]byte(openStream.name + "/2"))
			hb2Req := frontdoor.HeartbeatOf{
				Envelope: openStream.sealed, GatewaySeq: 2, Hash: hb2Hash[:],
				Usage: 20, Running: 30, EchoGranted: true,
			}
			hbRefusal, err := cluster.gw.Heartbeat(ctx, hb2Req)
			if err != nil || hbRefusal.Status != frontdoor.Retry {
				t.Fatalf("open stream heartbeat while settle log held = %+v, err=%v; want Retry with nil err",
					hbRefusal, err)
			}

			// Confirm the record topic still stages every full record while the
			// settle log stays held.
			stagedKeys := make([]store.StagedKey, len(heldSpecs))
			wantBodyByAuth := make(map[string][]byte, len(heldSpecs))
			for i, spec := range heldSpecs {
				stagedKeys[i] = store.StagedKey{AuthorizationID: spec.env.Auth, Digest: spec.digest[:]}
				wantBodyByAuth[spec.env.Auth] = spec.full
			}
			eventually(t, time.Minute, "full records staged while settle log is held", func() (bool, error) {
				staged, err := s.ReadStagedBatch(ctx, stagedKeys...)
				if err != nil || len(staged) != len(heldSpecs) {
					return false, err
				}
				for _, r := range staged {
					if !bytes.Equal(r.Body, wantBodyByAuth[r.AuthorizationID]) {
						return false, fmt.Errorf("staged body mismatch for %s", r.AuthorizationID)
					}
				}
				return true, nil
			})

			// Release the owner transport and the settle log gate.
			ownerGate.release()
			replayedIDs := gate.letGo(t, deliverHeld)
			if deliverHeld && len(replayedIDs) == 0 {
				t.Fatal("deliverHeld=true replayed zero held settle-log messages")
			}

			for _, spec := range toRetry {
				eventually(t, time.Minute, "retry of refused settle "+spec.name, func() (bool, error) {
					ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
						Envelope: spec.sealed, Charge: spec.charge, Full: spec.full, Money: spec.money,
					})
					if err != nil {
						return false, fmt.Errorf("client error retrying %s: %w", spec.name, err)
					}
					switch ans.Status {
					case frontdoor.Won, frontdoor.Recorded, frontdoor.Settled:
						return true, nil
					case frontdoor.Retry, frontdoor.Failed:
						return false, nil
					default:
						return false, fmt.Errorf("unexpected status %s: %+v", ans.Status, ans)
					}
				})
			}

			// Retry the open stream's heartbeat until the owner's publish
			// failure clears, then settle it cleanly.
			eventually(t, time.Minute, "open stream heartbeat accepted after release", func() (bool, error) {
				ans, err := cluster.gw.Heartbeat(ctx, hb2Req)
				if err != nil {
					return false, fmt.Errorf("client error on open stream heartbeat: %w", err)
				}
				switch ans.Status {
				case frontdoor.Accepted:
					return true, nil
				case frontdoor.Retry:
					return false, nil
				default:
					return false, fmt.Errorf("unexpected heartbeat status %s: %+v", ans.Status, ans)
				}
			})
			openAns, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
				Envelope: openStream.sealed, Charge: openStream.charge, Full: openStream.full, Money: openStream.money,
			})
			if err != nil || openAns.Status != frontdoor.Won || openAns.Charge != openStream.charge ||
				!bytes.Equal(openAns.Digest, openStream.digest[:]) {
				t.Fatalf("settle of open stream %s after release = %+v, err=%v; want Won charge=%d",
					openStream.name, openAns, err, openStream.charge)
			}

			allAuths := make(map[string]bool, len(specs))
			wantSpecs := make([]settledSpec, len(specs))
			allStagedKeys := make([]store.StagedKey, len(specs))
			for i, spec := range specs {
				allAuths[spec.env.Auth] = true
				wantSpecs[i] = settledSpec{
					auth:   spec.env.Auth,
					charge: spec.charge,
					digest: spec.digest,
					boot:   boot,
					full:   spec.full,
				}
				allStagedKeys[i] = store.StagedKey{AuthorizationID: spec.env.Auth, Digest: spec.digest[:]}
			}
			replayedSet := make(map[string]bool, len(replayedIDs))
			for _, id := range replayedIDs {
				replayedSet[id] = true
			}

			// Wait until every delayed delivery and every tested settle-log
			// message has been consumed and acknowledged, every record is
			// written, every pack is done, and staged records are dropped.
			eventually(t, 40*time.Second, "delayed deliveries consumed and all records written", func() (bool, error) {
				ackedReplayed := 0
				for _, m := range srv.Messages() {
					if m.Topic != faultSettleTopic {
						continue
					}
					if replayedSet[m.ID] {
						if m.Acks == 0 {
							return false, nil
						}
						ackedReplayed++
					}
					if r, err := record.Decode(m.Data); err == nil && allAuths[r.Auth] && m.Acks == 0 {
						return false, nil
					}
				}
				if ackedReplayed != len(replayedSet) {
					return false, nil
				}
				for _, spec := range wantSpecs {
					wd, err := s.WrittenDisposition(ctx, spec.auth)
					if err != nil || wd.From != "record" || wd.Outcome != "settled" ||
						!wd.Cost.Valid || wd.Cost.Int64 != spec.charge {
						return false, err
					}
				}
				packs, _, err := s.LoadWinners(ctx, ref)
				if err != nil {
					return false, err
				}
				done := 0
				for _, p := range packs {
					if len(p.Winners) == 0 {
						continue
					}
					if !p.WorkDoneAt.Valid {
						return false, nil
					}
					done += len(p.Winners)
				}
				if done < len(wantSpecs) {
					return false, nil
				}
				staged, err := s.ReadStagedBatch(ctx, allStagedKeys...)
				if err != nil || len(staged) != 0 {
					return false, err
				}
				loaded, err := s.Load(ctx, ref)
				return err == nil && len(loaded.Holds) == 0, err
			})

			checkLeaseBooksWhole(t, ctx, db, s, ws, ref, initialCredits, wantSpecs)
			checkOutcomePublications(t, srv, wantSpecs)
			lease, _, err := s.ReadLease(ctx, ref)
			if err != nil {
				t.Fatalf("read lease after recovery: %v", err)
			}
			if lease.DoorRaised != 35 || lease.ShortfallTotal != 0 {
				t.Fatalf("lease raises after drain fallback: door_raised=%d shortfall=%d, want 35 and 0",
					lease.DoorRaised, lease.ShortfallTotal)
			}

			// Retry two previously-Recorded settles after packs finish to
			// verify idempotent retries return the stored winner and never
			// double-charge. (Done after checking staged drops because
			// FrontDoor.Settle republishes the full record to the record topic.)
			for _, spec := range []reqSpec{heldSpecs[0], heldSpecs[2]} {
				retryAns, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
					Envelope: spec.sealed, Charge: spec.charge, Full: spec.full, Money: spec.money,
				})
				if err != nil {
					t.Fatalf("post-release retry of %s returned client error: %v", spec.name, err)
				}
				switch retryAns.Status {
				case frontdoor.Won:
					if retryAns.Charge != spec.charge || !bytes.Equal(retryAns.Digest, spec.digest[:]) {
						t.Fatalf("post-release retry of %s = %+v, want Won charge=%d with expected digest",
							spec.name, retryAns, spec.charge)
					}
				case frontdoor.Settled:
					if retryAns.Outcome != "settled" || !retryAns.CostKnown || retryAns.Cost != spec.charge ||
						!bytes.Equal(retryAns.Digest, spec.digest[:]) {
						t.Fatalf("post-release retry of %s = %+v, want Settled cost=%d with expected digest",
							spec.name, retryAns, spec.charge)
					}
				default:
					t.Fatalf("post-release retry of %s = %+v, want Won or Settled", spec.name, retryAns)
				}
			}
			if booked, err := s.Booked(ctx, ws); err != nil || booked != 225 {
				t.Fatalf("booked usage after retries = %d (err=%v), want 225", booked, err)
			}
			if got := cluster.alerts(); len(got) != 0 {
				t.Fatalf("expected no auditor alerts, got %v", got)
			}
		})
	}
}

type recordWriteKey struct {
	auth string
	kind string
}

// recordWriteTracker intercepts Spanner Commit RPCs tagged
// fastpath-write-records and counts every tr_lease_record row write by
// (authorization_id, kind).
type recordWriteTracker struct {
	mu      sync.Mutex
	writes  map[recordWriteKey]int
	commits int
	errors  int
}

func newRecordWriteTracker() *recordWriteTracker {
	return &recordWriteTracker{writes: map[recordWriteKey]int{}}
}

func (w *recordWriteTracker) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	cr, ok := req.(*sppb.CommitRequest)
	if !ok || cr.GetRequestOptions().GetTransactionTag() != "fastpath-write-records" {
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	err := invoker(ctx, method, req, reply, cc, opts...)
	w.mu.Lock()
	defer w.mu.Unlock()
	if err != nil {
		// The Spanner emulator serializes read-write transactions and answers
		// concurrent commits with Aborted, which spanner.Client.Apply retries
		// without committing the aborted attempt.
		if status.Code(err) != codes.Aborted {
			w.errors++
		}
		return err
	}
	if resp, ok := reply.(*sppb.CommitResponse); ok && resp.GetMultiplexedSessionRetry() != nil {
		return nil
	}
	w.commits++
	for _, m := range cr.GetMutations() {
		var op *sppb.Mutation_Write
		switch {
		case m.GetInsertOrUpdate() != nil:
			op = m.GetInsertOrUpdate()
		case m.GetInsert() != nil:
			op = m.GetInsert()
		case m.GetUpdate() != nil:
			op = m.GetUpdate()
		case m.GetReplace() != nil:
			op = m.GetReplace()
		}
		if op == nil || op.GetTable() != "tr_lease_record" {
			continue
		}
		authIdx, kindIdx := -1, -1
		for i, col := range op.GetColumns() {
			switch col {
			case "authorization_id":
				authIdx = i
			case "kind":
				kindIdx = i
			}
		}
		if authIdx < 0 || kindIdx < 0 {
			continue
		}
		for _, vals := range op.GetValues() {
			vs := vals.GetValues()
			if authIdx < len(vs) && kindIdx < len(vs) {
				k := recordWriteKey{auth: vs[authIdx].GetStringValue(), kind: vs[kindIdx].GetStringValue()}
				w.writes[k]++
			}
		}
	}
	return nil
}

// TestAuditorStoppedThenStarted stops the auditor, keeps an open stream
// heartbeating and settles requests meanwhile, advances one shared clock across
// the owner, auditor, and Pub/Sub over four simulated minutes in renewal-sized
// steps to verify the auditor-lag figure stays past its 120s page threshold for
// its 60s window, then starts a replacement auditor member and checks recovery:
// every outage message drains, lag drops under the threshold, every record and
// outcome is written once with exact contents, and all books balance.
func TestAuditorStoppedThenStarted(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	// Threshold and duration of fastpath_auditor_lag in infra/fastpath_alerts.tf
	// and docs/runbooks/fastpath-alerts.md.
	const (
		lagThreshold          = 120 * time.Second
		lagDuration           = 60 * time.Second
		initialCredits  int64 = 100_000
		heartbeatWindow       = 30 * time.Second
		stepInterval          = 20 * time.Second
		outageSteps           = 12 // 12 * 20s = 4m
	)
	boot := []byte("boot")

	t.Run("real_members_recovery", func(t *testing.T) {
		endsWithinAMinute(t)
		ctx := context.Background()
		dbName := storetest.UniqueID("audlag")[:20]
		adminDB, err := emulator.Database(ctx, dbName, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(adminDB.Close)

		writeTracker := newRecordWriteTracker()
		svcDB, err := emulator.Client(ctx, dbName,
			option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(writeTracker.unary)))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(svcDB.Close)

		ps, srv := fakePubSub(t)
		var clockOffset atomic.Int64
		var clockMu sync.Mutex
		var lastNow time.Time
		simClock := func() time.Time {
			clockMu.Lock()
			defer clockMu.Unlock()
			now := time.Now().Add(time.Duration(clockOffset.Load()))
			if !now.After(lastNow) {
				now = lastNow.Add(time.Nanosecond)
			}
			lastNow = now
			return now
		}
		srv.SetTimeNowFunc(simClock)
		// oldestUnackedAge mirrors pubsub.googleapis.com/subscription/oldest_unacked_message_age
		// (infra/fastpath_alerts.tf fastpath_auditor_lag, threshold 120s for 60s).
		oldestUnackedAge := func(now time.Time) (age time.Duration, unacked int) {
			var oldest time.Time
			for _, m := range srv.Messages() {
				if m.Topic != faultSettleTopic || m.Acks > 0 {
					continue
				}
				unacked++
				if oldest.IsZero() || m.PublishTime.Before(oldest) {
					oldest = m.PublishTime
				}
			}
			if unacked == 0 || now.Before(oldest) {
				return 0, unacked
			}
			return now.Sub(oldest), unacked
		}

		a, b := listen(t), listen(t)
		ws := ownedBy(t, adminDB, b, a, b)
		tune := func(cfg *Config) {
			longFaultTimeouts(cfg)
			// Keep Spanner's Window well ahead of the four-minute simulated
			// clock while shortening Grace and zeroing StreamReap so an open
			// stream that stopped heartbeating would be reaped during the outage.
			cfg.Store.Window = 20 * time.Minute
			cfg.Store.Skew = 10 * time.Second
			cfg.Store.PublishDeadline = 2 * time.Minute
			cfg.Store.Grace = 3 * time.Minute
			cfg.Owner.HeartbeatEvery = heartbeatWindow
			cfg.Owner.StreamReap = owner.StreamReap{}
		}
		cluster := startFaultCluster(t, svcDB, ps, a, b,
			func(_ bool, cfg *Config) {
				tune(cfg)
				cfg.ownerClock = simClock
			},
			func(cfg *Config) {
				tune(cfg)
				cfg.auditorClock = simClock
				cfg.Pending.Clock = simClock
			})

		sCfg := config(a)
		tune(&sCfg)
		s, err := store.New(adminDB, sCfg.Store)
		if err != nil {
			t.Fatal(err)
		}

		// Settle one warmup request and open a stream with its first heartbeat
		// while the first auditor runs.
		sealed0, env0 := admitted(t, cluster.gw, ws, "r0", b)
		full0, digest0 := makeFullRecord(t, "r0", boot, 25)
		ans0, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: sealed0, Charge: 25, Full: full0, Money: []byte(`{"cost":25}`),
		})
		if err != nil || ans0.Status != frontdoor.Won || ans0.Charge != 25 || !bytes.Equal(ans0.Digest, digest0[:]) {
			t.Fatalf("warmup settle r0: %+v %v", ans0, err)
		}
		ref := store.LeaseRef{Workspace: ws, LeaseID: env0.Lease}

		var streamSealed string
		var streamEnv frontdoor.Envelope
		eventually(t, time.Minute, "admission of open stream", func() (bool, error) {
			got, err := cluster.gw.Authorize(ctx, frontdoor.AuthorizeOf{
				Workspace: ws, Request: "s-open", Estimate: 40, Stream: true, Boot: boot,
			})
			if err != nil || got.Status != frontdoor.Admitted {
				return false, nil
			}
			e, err := frontdoor.Open(key, got.Envelope)
			if err != nil || e.Owner != b.Addr().String() {
				return false, err
			}
			streamSealed, streamEnv = got.Envelope, e
			return true, nil
		})
		if streamEnv.Lease != ref.LeaseID {
			t.Fatalf("open stream admitted on lease %s, want %s", streamEnv.Lease, ref.LeaseID)
		}
		hb1Hash := sha256.Sum256([]byte("s-open/1"))
		streamBasis, _ := json.Marshal(struct {
			Request string `json:"request"`
			Boot    []byte `json:"boot"`
		}{Request: "s-open", Boot: boot})
		hb1Ans, err := cluster.gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
			Envelope: streamSealed, GatewaySeq: 1, Hash: hb1Hash[:],
			Usage: 10, Running: 10, Basis: streamBasis,
		})
		if err != nil || hb1Ans.Status != frontdoor.Accepted || hb1Ans.Deadline.IsZero() {
			t.Fatalf("initial stream heartbeat: %+v %v", hb1Ans, err)
		}
		lastDeadline := hb1Ans.Deadline

		warmupIDs := map[string]bool{}
		for _, m := range srv.Messages() {
			if m.Topic != faultSettleTopic {
				continue
			}
			r, err := record.Decode(m.Data)
			if err != nil {
				continue
			}
			if (r.Kind == record.Settle && r.Auth == env0.Auth) ||
				(r.Kind == record.Heartbeat && r.Auth == streamEnv.Auth) {
				warmupIDs[m.ID] = true
			}
		}
		if len(warmupIDs) < 2 {
			t.Fatalf("expected warmup settle and stream heartbeat on settle log, found %d", len(warmupIDs))
		}

		eventually(t, time.Minute, "warmup settle and stream hold committed and acked", func() (bool, error) {
			acked := 0
			for _, m := range srv.Messages() {
				if warmupIDs[m.ID] && m.Acks > 0 {
					acked++
				}
			}
			if acked != len(warmupIDs) {
				return false, nil
			}
			wd, err := s.WrittenDisposition(ctx, env0.Auth)
			if err != nil || wd.From != "record" || wd.Outcome != "settled" ||
				!wd.Cost.Valid || wd.Cost.Int64 != 25 {
				return false, err
			}
			packs, _, err := s.LoadWinners(ctx, ref)
			if err != nil || len(packs) == 0 {
				return false, err
			}
			for _, p := range packs {
				if len(p.Winners) > 0 && !p.WorkDoneAt.Valid {
					return false, nil
				}
			}
			loaded, err := s.Load(ctx, ref)
			if err != nil || len(loaded.Holds) != 1 {
				return false, err
			}
			h := loaded.Holds[0]
			return h.AuthorizationID == streamEnv.Auth && h.SnapshotSeq.Valid && h.SnapshotSeq.Int64 == 1 &&
				h.RunningCharge.Valid && h.RunningCharge.Int64 == 10, nil
		})
		if age, _ := oldestUnackedAge(simClock()); age >= lagThreshold {
			t.Fatalf("before stopping auditor: age=%v, want under %v", age, lagThreshold)
		}

		// Stop the only auditor member, then settle four requests meanwhile.
		cluster.stopAuditor()

		wantSpecs := []settledSpec{
			{auth: env0.Auth, charge: 25, digest: digest0, boot: boot, full: full0},
		}
		outageSettleAuths := map[string]bool{}
		for i, charge := range []int64{30, 45, 50, 60} {
			name := fmt.Sprintf("r%d", i+1)
			sealed, env := admitted(t, cluster.gw, ws, name, b)
			if env.Lease != ref.LeaseID {
				t.Fatalf("%s admitted on lease %s, want %s", name, env.Lease, ref.LeaseID)
			}
			full, digest := makeFullRecord(t, name, boot, charge)
			ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
				Envelope: sealed, Charge: charge, Full: full, Money: []byte(fmt.Sprintf(`{"cost":%d}`, charge)),
			})
			if err != nil || ans.Status != frontdoor.Won || ans.Charge != charge || !bytes.Equal(ans.Digest, digest[:]) {
				t.Fatalf("settle %s while auditor stopped: %+v %v", name, ans, err)
			}
			wantSpecs = append(wantSpecs, settledSpec{
				auth: env.Auth, charge: charge, digest: digest, boot: boot, full: full,
			})
			outageSettleAuths[env.Auth] = true
		}

		// Record the starting lease expiry and membership heartbeats so each
		// step verifies the live nodes keep renewing as the four minutes pass.
		startLease, _, err := s.ReadLease(ctx, ref)
		if err != nil {
			t.Fatalf("read lease before outage advance: %v", err)
		}
		prevLeaseExpiry := startLease.Expiry
		prevMemberHB := map[string]time.Time{}
		members, _, err := s.Members(ctx)
		if err != nil {
			t.Fatalf("read members before outage advance: %v", err)
		}
		for _, m := range members {
			if m.Address == a.Addr().String() || m.Address == b.Addr().String() {
				prevMemberHB[m.Address] = m.HeartbeatAt
			}
		}
		if len(prevMemberHB) != 2 {
			t.Fatalf("expected ring rows for both nodes, got %v", prevMemberHB)
		}

		// Advance the shared owner, auditor, and Pub/Sub clock across four
		// minutes in 20s steps: at each step the owner renews its lease, the
		// open stream sends a heartbeat before its 30s deadline, and both nodes
		// keep renewing their ring membership.
		var prevAge time.Duration
		var crossedAt time.Duration
		var lastRunning int64
		for stepNum := 1; stepNum <= outageSteps; stepNum++ {
			step := time.Duration(stepNum) * stepInterval
			clockOffset.Store(int64(step))

			eventually(t, 40*time.Second, fmt.Sprintf("lease renewed at +%v", step), func() (bool, error) {
				cur, _, err := s.ReadLease(ctx, ref)
				if err != nil {
					return false, err
				}
				if cur.State != "open" {
					return false, fmt.Errorf("lease state became %q at +%v", cur.State, step)
				}
				if !cur.Expiry.After(prevLeaseExpiry) {
					return false, nil
				}
				prevLeaseExpiry = cur.Expiry
				return true, nil
			})

			seq := int64(stepNum + 1)
			hbHash := sha256.Sum256([]byte(fmt.Sprintf("s-open/%d", seq)))
			lastRunning = int64(10 + 2*stepNum)
			hbAns, err := cluster.gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
				Envelope: streamSealed, GatewaySeq: seq, Hash: hbHash[:],
				Usage: int64(10 + 5*stepNum), Running: lastRunning, Echoed: lastDeadline,
			})
			if err != nil || hbAns.Status != frontdoor.Accepted || !hbAns.Deadline.After(lastDeadline) {
				t.Fatalf("stream heartbeat %d at +%v: %+v err=%v", seq, step, hbAns, err)
			}
			lastDeadline = hbAns.Deadline

			if stepNum%3 == 0 {
				eventually(t, time.Minute, fmt.Sprintf("ring heartbeats renewed at +%v", step), func() (bool, error) {
					curMembers, _, err := s.Members(ctx)
					if err != nil {
						return false, err
					}
					renewed := 0
					for _, m := range curMembers {
						prev, ok := prevMemberHB[m.Address]
						if !ok {
							continue
						}
						if !m.Live || m.State != store.Serving {
							return false, fmt.Errorf("node %s live=%v state=%q at +%v", m.Address, m.Live, m.State, step)
						}
						if m.HeartbeatAt.After(prev) {
							renewed++
						}
					}
					if renewed != 2 {
						return false, nil
					}
					for _, m := range curMembers {
						if _, ok := prevMemberHB[m.Address]; ok {
							prevMemberHB[m.Address] = m.HeartbeatAt
						}
					}
					return true, nil
				})
			}

			age, unacked := oldestUnackedAge(simClock())
			if unacked < 4+stepNum {
				t.Fatalf("at +%v: unacked settle-log messages = %d, want at least %d", step, unacked, 4+stepNum)
			}
			if age <= prevAge {
				t.Fatalf("at +%v: oldest unacked age %v did not grow past %v", step, age, prevAge)
			}
			if step > lagThreshold && age <= lagThreshold {
				t.Fatalf("at +%v: oldest unacked age %v did not cross %v threshold", step, age, lagThreshold)
			}
			if age > lagThreshold && crossedAt == 0 {
				crossedAt = step
			}
			prevAge = age
		}
		if crossedAt == 0 || 4*time.Minute-crossedAt < lagDuration {
			t.Fatalf("auditor lag crossed %v at +%v; held past threshold for %v, want at least %v",
				lagThreshold, crossedAt, 4*time.Minute-crossedAt, lagDuration)
		}

		// Snapshot every unacked message produced during the outage so recovery
		// checks are scoped to them and never race fresh checkpoints.
		outageMsgIDs := map[string]bool{}
		seenOutageSettles := map[string]bool{}
		seenOutageHBs := 0
		seenOutageCheckpoints := 0
		for _, m := range srv.Messages() {
			if m.Topic != faultSettleTopic || m.Acks > 0 {
				continue
			}
			outageMsgIDs[m.ID] = true
			if r, err := record.Decode(m.Data); err == nil {
				switch {
				case r.Kind == record.Settle && outageSettleAuths[r.Auth]:
					seenOutageSettles[r.Auth] = true
				case r.Kind == record.Heartbeat && r.Auth == streamEnv.Auth:
					seenOutageHBs++
				case r.Kind == record.Checkpoint && r.Lease == ref.LeaseID:
					seenOutageCheckpoints++
				}
			}
		}
		if len(seenOutageSettles) != len(outageSettleAuths) || seenOutageHBs < outageSteps ||
			seenOutageCheckpoints < outageSteps {
			t.Fatalf("outage backlog missing messages: settles=%d/%d heartbeats=%d/%d checkpoints=%d/%d",
				len(seenOutageSettles), len(outageSettleAuths), seenOutageHBs, outageSteps,
				seenOutageCheckpoints, outageSteps)
		}

		// Start a replacement auditor member at +4m and wait for it to catch up.
		var alert2Mu sync.Mutex
		var alerts2 []string
		member2 := config(a)
		tune(&member2)
		member2.Admission, member2.Address, member2.Listener = false, storetest.UniqueID("auditor2"), nil
		member2.auditorClock = simClock
		member2.Pending.Clock = simClock
		member2.Alert = func(subject, what string) {
			alert2Mu.Lock()
			alerts2 = append(alerts2, what+": "+subject)
			alert2Mu.Unlock()
		}
		start(t, member2, Clients{Spanner: svcDB, PubSub: ps})

		eventually(t, time.Minute, "replacement auditor drained outage backlog and applied open stream holds", func() (bool, error) {
			ackedOutage := 0
			for _, m := range srv.Messages() {
				if outageMsgIDs[m.ID] {
					if m.Acks == 0 {
						return false, nil
					}
					ackedOutage++
				}
			}
			if ackedOutage != len(outageMsgIDs) {
				return false, nil
			}
			if age, _ := oldestUnackedAge(simClock()); age >= lagThreshold {
				return false, nil
			}
			for _, spec := range wantSpecs {
				wd, err := s.WrittenDisposition(ctx, spec.auth)
				if err != nil || wd.From != "record" || wd.Outcome != "settled" ||
					!wd.Cost.Valid || wd.Cost.Int64 != spec.charge {
					return false, err
				}
			}
			packs, _, err := s.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			done := 0
			for _, p := range packs {
				if len(p.Winners) == 0 {
					continue
				}
				if !p.WorkDoneAt.Valid {
					return false, nil
				}
				done += len(p.Winners)
			}
			if done != len(wantSpecs) {
				return false, nil
			}
			loaded, err := s.Load(ctx, ref)
			if err != nil || len(loaded.Holds) != 1 {
				return false, err
			}
			h := loaded.Holds[0]
			return h.AuthorizationID == streamEnv.Auth &&
				h.SnapshotSeq.Valid && h.SnapshotSeq.Int64 == int64(outageSteps+1) &&
				h.RunningCharge.Valid && h.RunningCharge.Int64 == lastRunning &&
				h.Deadline.Equal(lastDeadline), nil
		})

		if age, _ := oldestUnackedAge(simClock()); age >= lagThreshold {
			t.Fatalf("after recovery: age=%v, want under %v", age, lagThreshold)
		}

		// Settle the stream that stayed open through the outage and verify its
		// settle drains and closes out the hold.
		streamFull, streamDigest := makeFullRecord(t, "s-open", boot, 38)
		streamAns, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: streamSealed, Charge: 38, Full: streamFull, Money: []byte(`{"cost":38}`),
		})
		if err != nil || streamAns.Status != frontdoor.Won || streamAns.Charge != 38 ||
			!bytes.Equal(streamAns.Digest, streamDigest[:]) {
			t.Fatalf("settle open stream after recovery: %+v %v", streamAns, err)
		}
		wantSpecs = append(wantSpecs, settledSpec{
			auth: streamEnv.Auth, charge: 38, digest: streamDigest, boot: boot, full: streamFull,
		})

		var streamSettleMsgID string
		for _, m := range srv.Messages() {
			if m.Topic != faultSettleTopic {
				continue
			}
			if r, err := record.Decode(m.Data); err == nil && r.Kind == record.Settle && r.Auth == streamEnv.Auth {
				streamSettleMsgID = m.ID
			}
		}
		if streamSettleMsgID == "" {
			t.Fatal("open stream settle message not found on settle log")
		}

		allStagedKeys := make([]store.StagedKey, len(wantSpecs))
		for i, spec := range wantSpecs {
			allStagedKeys[i] = store.StagedKey{AuthorizationID: spec.auth, Digest: spec.digest[:]}
		}
		eventually(t, time.Minute, "open stream settle booked, records written, and staged dropped", func() (bool, error) {
			for _, m := range srv.Messages() {
				if m.ID == streamSettleMsgID && m.Acks == 0 {
					return false, nil
				}
			}
			wd, err := s.WrittenDisposition(ctx, streamEnv.Auth)
			if err != nil || wd.From != "record" || wd.Outcome != "settled" ||
				!wd.Cost.Valid || wd.Cost.Int64 != 38 {
				return false, err
			}
			packs, _, err := s.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			done := 0
			for _, p := range packs {
				if len(p.Winners) == 0 {
					continue
				}
				if !p.WorkDoneAt.Valid {
					return false, nil
				}
				done += len(p.Winners)
			}
			if done != len(wantSpecs) {
				return false, nil
			}
			staged, err := s.ReadStagedBatch(ctx, allStagedKeys...)
			if err != nil || len(staged) != 0 {
				return false, err
			}
			loaded, err := s.Load(ctx, ref)
			return err == nil && len(loaded.Holds) == 0, err
		})

		checkLeaseBooksWhole(t, ctx, adminDB, s, ws, ref, initialCredits, wantSpecs)
		checkOutcomePublications(t, srv, wantSpecs)

		// Verify WriteRecords wrote each (authorization_id, kind) row once
		// rather than masking duplicate overwrites behind InsertOrUpdate.
		writeTracker.mu.Lock()
		writeErrs := writeTracker.errors
		gotWrites := map[recordWriteKey]int{}
		for k, v := range writeTracker.writes {
			gotWrites[k] = v
		}
		writeTracker.mu.Unlock()
		if writeErrs != 0 {
			t.Fatalf("fastpath-write-records saw %d failed commits, want 0", writeErrs)
		}
		if len(gotWrites) != 2*len(wantSpecs) {
			t.Fatalf("tr_lease_record distinct write keys = %d, want %d: %v", len(gotWrites), 2*len(wantSpecs), gotWrites)
		}
		for _, spec := range wantSpecs {
			for _, kind := range []string{"generation", "activity"} {
				k := recordWriteKey{auth: spec.auth, kind: kind}
				if gotWrites[k] != 1 {
					t.Fatalf("tr_lease_record write count for (%s, %s) = %d, want 1", spec.auth, kind, gotWrites[k])
				}
			}
		}

		if age, _ := oldestUnackedAge(simClock()); age >= lagThreshold {
			t.Fatalf("after final settle: age=%v, want under %v", age, lagThreshold)
		}
		if got := cluster.alerts(); len(got) != 0 {
			t.Fatalf("expected no alerts from first cluster, got %v", got)
		}
		alert2Mu.Lock()
		got2 := slices.Clone(alerts2)
		alert2Mu.Unlock()
		if len(got2) != 0 {
			t.Fatalf("expected no alerts from replacement auditor, got %v", got2)
		}
	})

	// Show with an injected clock that auditor.Runtime's own lag gauge
	// (PendingSnapshot and TakeTally OldestDeliveryAgeMs, logged on
	// "fastpath auditor:") tracks the age of the oldest unhandled delivery
	// across four simulated minutes and resets to zero once handled.
	t.Run("runtime_oldest_delivery_age_clock", func(t *testing.T) {
		endsWithinAMinute(t)
		ref := store.LeaseRef{Workspace: "ws-lag-clock", LeaseID: "L-lag-clock"}
		fake, realStore := newFakeCommitStore(t, ref, 1000)
		t0 := time.Date(2026, 12, 16, 2, 0, 0, 0, time.UTC)
		fake.SetCommitResponse(t0.Add(4*time.Minute), &sppb.CommitResponse_CommitStats{MutationCount: 38})

		clock := &stepClock{t: t0}
		inCommit := make(chan struct{})
		releaseCommit := make(chan struct{})
		openCommit := sync.OnceFunc(func() { close(releaseCommit) })
		var entered sync.Once
		st := &stubAuditorStore{
			real:  realStore,
			ref:   ref,
			alloc: 1000,
			commit: func(cctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				entered.Do(func() { close(inCommit) })
				<-releaseCommit
				return realStore.Commit(context.WithoutCancel(cctx), reqs)
			},
		}
		rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
		rt.InitTally(t0)

		src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
		d := encodeRefundDelivery(t, ref, 1, "a1", t0)
		src.ch <- d

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			defer close(runDone)
			_ = rt.Run(runCtx, src)
		}()
		t.Cleanup(func() {
			openCommit()
			cancelRun()
			<-runDone
		})

		select {
		case <-inCommit:
		case <-time.After(time.Minute):
			t.Fatal("auditor did not enter commit")
		}

		for _, step := range []time.Duration{
			time.Minute,
			2*time.Minute + 10*time.Second,
			4 * time.Minute,
		} {
			clock.set(t0.Add(step))
			count, _, ageMs := rt.PendingSnapshot(clock.now())
			if count != 1 || ageMs != step.Milliseconds() {
				t.Fatalf("at +%v: PendingSnapshot count=%d ageMs=%d, want 1 and %d",
					step, count, ageMs, step.Milliseconds())
			}
			tl := rt.TakeTally(clock.now().Truncate(time.Minute), clock.now(), 60, false)
			if tl.PendingCount != 1 || tl.OldestDeliveryAgeMs != step.Milliseconds() {
				t.Fatalf("at +%v: TakeTally pending=%d oldest_delivery_age_ms=%d, want 1 and %d",
					step, tl.PendingCount, tl.OldestDeliveryAgeMs, step.Milliseconds())
			}
			if step > lagThreshold && tl.OldestDeliveryAgeMs <= lagThreshold.Milliseconds() {
				t.Fatalf("at +%v: oldest_delivery_age_ms=%d did not pass %d",
					step, tl.OldestDeliveryAgeMs, lagThreshold.Milliseconds())
			}
		}

		openCommit()
		d.waitAck(t, "delivery committed and acked")

		// Runtime.ack closes the delivery's ack waiter before decrementing
		// pendingCount and clearing oldestReceivedUnixNano; wait for that
		// accounting transition before reading the gauges.
		eventually(t, 40*time.Second, "runtime pending accounting cleared", func() (bool, error) {
			count, bytes, ageMs := rt.PendingSnapshot(clock.now())
			return count == 0 && bytes == 0 && ageMs == 0, nil
		})
		count, bytes, ageMs := rt.PendingSnapshot(clock.now())
		if count != 0 || bytes != 0 || ageMs != 0 {
			t.Fatalf("after recovery: PendingSnapshot count=%d bytes=%d ageMs=%d, want 0, 0, and 0",
				count, bytes, ageMs)
		}
		tl := rt.TakeTally(clock.now().Truncate(time.Minute), clock.now(), 60, false)
		if tl.PendingCount != 0 || tl.PendingBytes != 0 || tl.OldestDeliveryAgeMs != 0 {
			t.Fatalf("after recovery: TakeTally pending=%d bytes=%d oldest_delivery_age_ms=%d, want 0, 0, and 0",
				tl.PendingCount, tl.PendingBytes, tl.OldestDeliveryAgeMs)
		}
	})
}

const fastpathModulePrefix = "github.com/Lore-Hex/quill-router/fastpath/"

type txTrace struct {
	prevTxID string
	node     string // whose transaction it is, where its statements say
	canceled bool   // one of its calls was canceled after its node was stopped
	writes   []string
	markPack string
}

type abortedCommit struct {
	txID    string
	opKey   string
	tag     string
	callID  uintptr
	retried bool
	later   []string
}

type leaseGate struct {
	ref     store.LeaseRef
	release chan struct{}
}

// abortFirstCommitInterceptor tracks Spanner read-write transactions across
// unary and streaming RPCs by calling store function (not by transaction tag
// alone). When injectAbort is true, it answers the first mutating Commit at
// each commit site with Aborted (rolling back the emulator transaction without
// forwarding Commit) and verifies that a retry of the same transaction chain
// commits the same logical operation.
type abortFirstCommitInterceptor struct {
	injectAbort bool

	mu                  sync.Mutex
	txs                 map[string]*txTrace
	aborted             map[string]*abortedCommit
	committed           map[string]int
	mutatingCommitted   map[string]int
	untagged            int
	legalRollbacks      []string
	unexpectedRollbacks []string
	stopped             map[string]bool   // nodes the test has stopped
	renewing            map[string]string // by goroutine: the renewal it is at
	attributed          int               // reads of renewals that checkRenewing looked at
	misattributed       []string
	closedPackCommitted map[string]bool
	commitGate          *leaseGate
	markDoneGate        *leaseGate
}

func newAbortFirstCommitInterceptor(injectAbort bool) *abortFirstCommitInterceptor {
	return &abortFirstCommitInterceptor{
		injectAbort:         injectAbort,
		txs:                 map[string]*txTrace{},
		aborted:             map[string]*abortedCommit{},
		committed:           map[string]int{},
		mutatingCommitted:   map[string]int{},
		stopped:             map[string]bool{},
		renewing:            map[string]string{},
		closedPackCommitted: map[string]bool{},
	}
}

// stopping says the test is about to stop node: a renewal of its leases that
// the stop cancels is rolled back. One that fails for another reason is not
// excused, so each such rollback needs a call that failed as canceled.
func (a *abortFirstCommitInterceptor) stopping(node string) {
	a.mu.Lock()
	a.stopped[node] = true
	a.mu.Unlock()
}

// abortRetried reports whether no abort at site still waits for its retry.
func (a *abortFirstCommitInterceptor) abortRetried(site string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	ab := a.aborted[site]
	return ab == nil || ab.retried
}

func (a *abortFirstCommitInterceptor) holdCommit(ref store.LeaseRef) {
	a.mu.Lock()
	a.commitGate = &leaseGate{ref: ref, release: make(chan struct{})}
	a.mu.Unlock()
}

func (a *abortFirstCommitInterceptor) releaseCommit() {
	a.mu.Lock()
	g := a.commitGate
	a.commitGate = nil
	a.mu.Unlock()
	if g != nil {
		close(g.release)
	}
}

func (a *abortFirstCommitInterceptor) holdMarkPackDone(ref store.LeaseRef) {
	a.mu.Lock()
	a.markDoneGate = &leaseGate{ref: ref, release: make(chan struct{})}
	a.mu.Unlock()
}

func (a *abortFirstCommitInterceptor) releaseMarkPackDone() {
	a.mu.Lock()
	g := a.markDoneGate
	a.markDoneGate = nil
	a.mu.Unlock()
	if g != nil {
		close(g.release)
	}
}

func (a *abortFirstCommitInterceptor) txLocked(id string) *txTrace {
	tr := a.txs[id]
	if tr == nil {
		tr = &txTrace{}
		a.txs[id] = tr
	}
	return tr
}

func (a *abortFirstCommitInterceptor) recordTxStart(txID, prevTxID string) {
	if txID == "" {
		return
	}
	a.mu.Lock()
	tr := a.txLocked(txID)
	if prevTxID != "" && tr.prevTxID == "" {
		tr.prevTxID = prevTxID
	}
	a.mu.Unlock()
}

// recordTxNode notes that a transaction renews the leases of node.
func (a *abortFirstCommitInterceptor) recordTxNode(txID, node string) {
	if txID == "" || node == "" {
		return
	}
	a.mu.Lock()
	a.txLocked(txID).node = node
	a.renewing[goroutineID()] = txID
	a.mu.Unlock()
}

// isCanceled reports whether a call failed because it was canceled. That its
// context has ended by now does not say so: it may have failed before.
func isCanceled(err error) bool {
	return errors.Is(err, context.Canceled) || status.Code(err) == codes.Canceled
}

// recordTxFailed notes that a call of a transaction was canceled.
func (a *abortFirstCommitInterceptor) recordTxFailed(txID string, err error) {
	if txID == "" || !isCanceled(err) {
		return
	}
	a.mu.Lock()
	a.canceledLocked(txID)
	a.mu.Unlock()
}

// canceledLocked: only a cancellation that finds the node stopped can be the
// work of that stop, which is announced before it is made. An earlier one is a
// fault, however late the rollback comes.
func (a *abortFirstCommitInterceptor) canceledLocked(txID string) {
	if tr := a.txLocked(txID); a.stopped[tr.node] {
		tr.canceled = true
	}
}

// goroutineID names the calling goroutine. No other one ever gets the same id.
func goroutineID() string {
	var buf [64]byte
	return strings.Fields(string(buf[:runtime.Stack(buf[:], false)]))[1]
}

// recordReadFailed notes that a read was canceled before it could say which
// transaction it was for. A renewal makes its update, its read and its commit or
// rollback one after the other on one goroutine, so the read is for the renewal
// that this goroutine is at. Any other goroutine's calls say nothing about it.
func (a *abortFirstCommitInterceptor) recordReadFailed(err error) {
	if !isCanceled(err) {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if txID, ok := a.renewing[goroutineID()]; ok {
		a.canceledLocked(txID)
	}
}

// checkRenewing checks that rule on a read that does say which transaction it
// is for.
func (a *abortFirstCommitInterceptor) checkRenewing(txID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	at, renewing := a.renewing[goroutineID()]
	if tr := a.txs[txID]; tr != nil && tr.node != "" {
		a.attributed++
		if at != txID {
			a.misattributed = append(a.misattributed, fmt.Sprintf("the read of %s is taken for one of %q", txID, at))
		}
	} else if renewing {
		a.misattributed = append(a.misattributed, fmt.Sprintf("a read of %s, which is no renewal, during %s", txID, at))
	}
}

func (a *abortFirstCommitInterceptor) recordTxWrite(txID, op, markPack string) {
	if txID == "" || op == "" {
		return
	}
	a.mu.Lock()
	tr := a.txLocked(txID)
	tr.writes = append(tr.writes, op)
	if markPack != "" {
		tr.markPack = markPack
	}
	a.mu.Unlock()
}

func (a *abortFirstCommitInterceptor) isRetryOfLocked(txID, wantAbortedTxID string) bool {
	cur := txID
	for range 32 {
		tr := a.txs[cur]
		if tr == nil || tr.prevTxID == "" {
			return false
		}
		if tr.prevTxID == wantAbortedTxID {
			return true
		}
		cur = tr.prevTxID
	}
	return false
}

func (a *abortFirstCommitInterceptor) dialOptions() []option.ClientOption {
	return []option.ClientOption{
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(a.unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(a.stream)),
	}
}

func commitSiteFromStack() string {
	var pcs [48]uintptr
	n := runtime.Callers(2, pcs[:])
	frames := runtime.CallersFrames(pcs[:n])
	for {
		fr, more := frames.Next()
		if strings.HasPrefix(fr.Function, fastpathModulePrefix) {
			rest := strings.TrimPrefix(fr.Function, fastpathModulePrefix)
			slash := strings.LastIndex(rest, "/")
			dot := strings.Index(rest[slash+1:], ".")
			if dot >= 0 {
				pkg := rest[:slash+1+dot]
				fn := rest[slash+1+dot+1:]
				if idx := strings.Index(fn, ".func"); idx >= 0 {
					fn = fn[:idx]
				}
				site := pkg + ":" + fn
				switch site {
				case "internal/service:(*abortFirstCommitInterceptor).unary",
					"internal/service:(*abortFirstCommitInterceptor).stream",
					"internal/service:commitSiteFromStack",
					"internal/store:(*Store).conditional",
					"internal/store:(*Store).holdTxn":
				default:
					return site
				}
			}
		}
		if !more {
			break
		}
	}
	return "unknown"
}

func txSelectorPrevID(sel *sppb.TransactionSelector) string {
	if sel == nil {
		return ""
	}
	if b := sel.GetBegin(); b != nil {
		if rw := b.GetReadWrite(); rw != nil && len(rw.GetMultiplexedSessionPreviousTransactionId()) > 0 {
			return hex.EncodeToString(rw.GetMultiplexedSessionPreviousTransactionId())
		}
	}
	return ""
}

// dmlFirstCommitSites are the commit sites whose transaction begins with its
// first statement, a DML one. The client's retry of such a transaction names no
// earlier one (spanner v1.88.0), so its retry is known by its call's context
// (callContextID). Every other site's names the one that was aborted.
var dmlFirstCommitSites = map[string]bool{
	"internal/store:(*Store).Heartbeat":           true,
	"internal/store:(*Store).Renew":               true,
	"internal/store:(*Store).Revoke":              true,
	"internal/store:(*Store).OwnerMarkDraining":   true,
	"internal/store:(*Store).AuditorMarkDraining": true,
	"internal/store:(*Store).StopForGap":          true,
	"internal/store:(*Store).StopForAge":          true,
	"internal/store:(*Store).markOpenPack":        true,
}

// callContextID tells one store call from another: the address of the context that
// the client made for it, which is under the metadata and the hour that gax gives a
// commit. The retries within a call share it, and a call made later, after the first
// was given up, has another. A deadline would not do: Renew has none of its own.
func callContextID(ctx context.Context) uintptr {
	if ctx == nil {
		return 0
	}
	v := reflect.ValueOf(ctx)
	for range 16 {
		if !v.IsValid() {
			return 0
		}
		if v.Kind() == reflect.Interface {
			v = v.Elem()
			continue
		}
		if v.Kind() != reflect.Pointer || v.IsNil() {
			return 0
		}
		name := v.Type().Elem().Name()
		if name == "cancelCtx" {
			return v.Pointer()
		}
		elem := v.Elem()
		if name == "timerCtx" {
			if d, ok := ctx.Deadline(); ok && time.Until(d) <= 30*time.Minute {
				return v.Pointer()
			}
			if cc := elem.FieldByName("cancelCtx"); cc.IsValid() {
				v = cc.FieldByName("Context")
				continue
			}
			return v.Pointer()
		}
		parent := elem.FieldByName("Context")
		if !parent.IsValid() {
			return v.Pointer()
		}
		v = parent
	}
	return 0
}

// TestOnlyACanceledRenewalOfAStoppedNodeIsExcused: the interceptor above lets a
// renewal be rolled back when the stop of its node canceled it, and for no other
// reason.
func TestOnlyACanceledRenewalOfAStoppedNodeIsExcused(t *testing.T) {
	canceled, internal := status.Error(codes.Canceled, "context canceled"), status.Error(codes.Internal, "broken")
	// A read that fails before there is a request, so nothing says what it is for.
	read := func(a *abortFirstCommitInterceptor, err error) {
		_, got := a.stream(t.Context(), nil, nil, "", func(context.Context, *grpc.StreamDesc, *grpc.ClientConn, string,
			...grpc.CallOption) (grpc.ClientStream, error) {
			return nil, err
		})
		if got != err {
			t.Errorf("stream returned %v, want %v", got, err)
		}
	}
	// elsewhere does something on a goroutine of its own, as another renewal or
	// any other call of the node would.
	elsewhere := func(do func()) {
		done := make(chan struct{})
		go func() {
			defer close(done)
			do()
		}()
		<-done
	}
	begin := func(a *abortFirstCommitInterceptor, txID string) {
		a.recordTxStart(txID, "")
		a.recordTxNode(txID, "node")
	}
	rollBack := func(a *abortFirstCommitInterceptor, txID string) {
		id, err := hex.DecodeString(txID)
		if err != nil {
			t.Fatal(err)
		}
		if err := a.unary(t.Context(), "", &sppb.RollbackRequest{TransactionId: id}, new(emptypb.Empty), nil,
			func(context.Context, string, any, any, *grpc.ClientConn, ...grpc.CallOption) error { return nil }); err != nil {
			t.Fatal(err)
		}
	}
	for name, c := range map[string]struct {
		running bool // the node is not stopped at first
		do      func(a *abortFirstCommitInterceptor)
		want    bool
	}{
		"its read is canceled":        {false, func(a *abortFirstCommitInterceptor) { read(a, canceled) }, true},
		"in the context's own words":  {false, func(a *abortFirstCommitInterceptor) { read(a, context.Canceled) }, true},
		"another of its calls":        {false, func(a *abortFirstCommitInterceptor) { a.recordTxFailed("aa", canceled) }, true},
		"but nobody stopped the node": {true, func(a *abortFirstCommitInterceptor) { read(a, canceled) }, false},
		"its read is canceled before the stop": {true, func(a *abortFirstCommitInterceptor) {
			read(a, canceled)
			a.stopping("node")
		}, false},
		"another of its calls is canceled before the stop": {true, func(a *abortFirstCommitInterceptor) {
			a.recordTxFailed("aa", canceled)
			a.stopping("node")
		}, false},
		"its read breaks":             {false, func(a *abortFirstCommitInterceptor) { read(a, internal) }, false},
		"another of its calls breaks": {false, func(a *abortFirstCommitInterceptor) { a.recordTxFailed("aa", internal) }, false},
		"its read is late":            {false, func(a *abortFirstCommitInterceptor) { read(a, status.Error(codes.DeadlineExceeded, "")) }, false},
		"its read ends":               {false, func(a *abortFirstCommitInterceptor) { read(a, io.EOF) }, false},
		"it breaks, then another call is canceled": {false, func(a *abortFirstCommitInterceptor) {
			read(a, internal)
			elsewhere(func() { read(a, canceled) })
		}, false},
		"it breaks, then another renewal is canceled": {false, func(a *abortFirstCommitInterceptor) {
			read(a, internal)
			elsewhere(func() {
				begin(a, "bb")
				read(a, canceled)
			})
		}, false},
		"it breaks, then the same goroutine's next call is canceled": {false, func(a *abortFirstCommitInterceptor) {
			read(a, internal)
			rollBack(a, "aa")
			read(a, canceled)
		}, false},
	} {
		t.Run(name, func(t *testing.T) {
			a := newAbortFirstCommitInterceptor(false)
			begin(a, "aa")
			if !c.running {
				a.stopping("node")
			}
			c.do(a)
			a.mu.Lock()
			defer a.mu.Unlock()
			if got := a.txs["aa"].canceled; got != c.want {
				t.Errorf("excused = %v, want %v", got, c.want)
			}
		})
	}
	t.Run("the first call of a second try, begun on its own, is canceled", func(t *testing.T) {
		a := newAbortFirstCommitInterceptor(false)
		a.stopping("node")
		id := []byte{0xcc}
		if err := a.unary(t.Context(), "", &sppb.BeginTransactionRequest{}, &sppb.Transaction{Id: id}, nil,
			func(context.Context, string, any, any, *grpc.ClientConn, ...grpc.CallOption) error { return nil }); err != nil {
			t.Fatal(err)
		}
		renewal := &sppb.ExecuteBatchDmlRequest{
			Transaction: &sppb.TransactionSelector{Selector: &sppb.TransactionSelector_Id{Id: id}},
			Statements: []*sppb.ExecuteBatchDmlRequest_Statement{{Params: &structpb.Struct{
				Fields: map[string]*structpb.Value{"node": structpb.NewStringValue("node")}}}},
		}
		if err := a.unary(t.Context(), "", renewal, &sppb.ExecuteBatchDmlResponse{}, nil,
			func(context.Context, string, any, any, *grpc.ClientConn, ...grpc.CallOption) error { return canceled }); err != canceled {
			t.Fatalf("unary returned %v, want %v", err, canceled)
		}
		a.mu.Lock()
		defer a.mu.Unlock()
		if !a.txs["cc"].canceled {
			t.Error("the stop canceled the renewal, and its rollback is not excused")
		}
	})
}

func formatProtoValue(v *structpb.Value) string {
	if v == nil {
		return "NULL"
	}
	switch k := v.GetKind().(type) {
	case *structpb.Value_NullValue:
		return "NULL"
	case *structpb.Value_StringValue:
		return k.StringValue
	case *structpb.Value_NumberValue:
		return strconv.FormatFloat(k.NumberValue, 'g', -1, 64)
	case *structpb.Value_BoolValue:
		return strconv.FormatBool(k.BoolValue)
	case *structpb.Value_ListValue:
		parts := make([]string, len(k.ListValue.GetValues()))
		for i, item := range k.ListValue.GetValues() {
			parts[i] = formatProtoValue(item)
		}
		return "[" + strings.Join(parts, ",") + "]"
	case *structpb.Value_StructValue:
		keys := make([]string, 0, len(k.StructValue.GetFields()))
		for key := range k.StructValue.GetFields() {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		parts := make([]string, 0, len(keys))
		for _, key := range keys {
			parts = append(parts, key+"="+formatProtoValue(k.StructValue.GetFields()[key]))
		}
		return "{" + strings.Join(parts, ",") + "}"
	default:
		return ""
	}
}

var stableDMLParamKeys = map[string]bool{
	"a": true, "address": true, "amount": true, "charge": true, "day": true,
	"epoch": true, "estimate": true, "ids": true, "key": true, "kind": true,
	"l": true, "micro": true, "month": true, "node": true, "r": true,
	"raise": true, "read": true, "region": true, "released": true, "retire": true,
	"rise": true, "s": true, "seen": true, "seq": true, "shard": true, "state": true,
	"stored": true, "total": true, "v": true, "w": true, "week": true,
	"window": true, "wshard": true,
}

func dmlWriteOp(sql string, params *structpb.Struct) (op string, markPack string, isWrite bool) {
	s := strings.TrimSpace(sql)
	for strings.HasPrefix(s, "@{") {
		end := strings.Index(s, "}")
		if end < 0 {
			break
		}
		s = strings.TrimSpace(s[end+1:])
	}
	fields := strings.Fields(s)
	if len(fields) < 2 {
		return "", "", false
	}
	verb := strings.ToUpper(fields[0])
	var table string
	switch verb {
	case "INSERT":
		if len(fields) >= 3 && strings.ToUpper(fields[1]) == "INTO" {
			table = fields[2]
		} else {
			table = fields[1]
		}
	case "UPDATE":
		table = fields[1]
	case "DELETE":
		if len(fields) >= 3 && strings.ToUpper(fields[1]) == "FROM" {
			table = fields[2]
		} else {
			table = fields[1]
		}
	default:
		return "", "", false
	}
	if idx := strings.IndexAny(table, "(@"); idx >= 0 {
		table = table[:idx]
	}
	var kv []string
	if params != nil {
		keys := make([]string, 0, len(params.GetFields()))
		for k := range params.GetFields() {
			if stableDMLParamKeys[k] {
				keys = append(keys, k)
			}
		}
		sort.Strings(keys)
		for _, k := range keys {
			kv = append(kv, k+"="+formatProtoValue(params.GetFields()[k]))
		}
		if verb == "UPDATE" && table == "tr_lease_winners" {
			f := params.GetFields()
			if f["w"] != nil && f["l"] != nil && f["v"] != nil {
				markPack = formatProtoValue(f["w"]) + "|" + formatProtoValue(f["l"]) + "|" + formatProtoValue(f["v"])
			}
		}
	}
	return fmt.Sprintf("dml:%s:%s:%s", verb, table, strings.Join(kv, ",")), markPack, true
}

var stableMutationCols = map[string]map[string]bool{
	"tr_fastpath_member":              {"address": true, "epoch": true, "state": true},
	"tr_lease":                        {"workspace_id": true, "lease_id": true},
	"tr_lease_donor":                  {"workspace_id": true, "lease_id": true, "credit_shard": true, "allocation": true},
	"tr_lease_hold":                   {"workspace_id": true, "lease_id": true, "authorization_id": true},
	"tr_lease_handoff":                {"workspace_id": true, "lease_id": true, "chunk_seq": true},
	"tr_lease_winners":                {"workspace_id": true, "lease_id": true, "commit_version": true, "winner_count": true},
	"tr_lease_staged":                 {"authorization_id": true, "record_digest": true, "workspace_id": true, "lease_id": true},
	"tr_lease_record":                 {"authorization_id": true, "kind": true, "workspace_id": true, "lease_id": true, "outcome": true, "cost": true},
	"tr_lease_quarantine":             {"authorization_id": true, "reason": true},
	"tr_reservation":                  {"reservation_id": true, "authorization_id": true, "workspace_id": true},
	"tr_gateway_authorization":        {"authorization_id": true, "workspace_id": true, "lease_id": true},
	"tr_generation":                   {"generation_id": true, "workspace_id": true, "key_hash": true},
	"tr_operational_analytics_outbox": {"shard": true, "event_kind": true, "event_id": true},
	"tr_analytics_outbox":             {"shard": true, "event_id": true},
	"tr_settle_followup":              {"workspace_id": true, "key_hash": true, "spend_window": true, "window_start": true, "generation": true, "total": true},
}

var volatileMutationCols = map[string]bool{
	"due_at": true, "pending_since": true, "terminal_at": true,
	"commit_ts": true, "quarantined_at": true, "updated_at": true,
}

func mutationWriteOps(mutations []*sppb.Mutation) []string {
	var ops []string
	formatWrite := func(kind string, w *sppb.Mutation_Write) {
		tbl := w.GetTable()
		cols := w.GetColumns()
		keep := stableMutationCols[tbl]
		for _, row := range w.GetValues() {
			var parts []string
			for i, col := range cols {
				if i >= len(row.GetValues()) {
					break
				}
				if keep != nil {
					if !keep[col] {
						continue
					}
				} else if volatileMutationCols[col] {
					continue
				}
				parts = append(parts, col+"="+formatProtoValue(row.GetValues()[i]))
			}
			sort.Strings(parts)
			ops = append(ops, fmt.Sprintf("mut:%s:%s:%s", kind, tbl, strings.Join(parts, ",")))
		}
	}
	for _, m := range mutations {
		switch op := m.GetOperation().(type) {
		case *sppb.Mutation_Insert:
			formatWrite("insert", op.Insert)
		case *sppb.Mutation_Update:
			formatWrite("update", op.Update)
		case *sppb.Mutation_InsertOrUpdate:
			formatWrite("upsert", op.InsertOrUpdate)
		case *sppb.Mutation_Replace:
			formatWrite("replace", op.Replace)
		case *sppb.Mutation_Delete_:
			d := op.Delete
			var keys []string
			for _, k := range d.GetKeySet().GetKeys() {
				keys = append(keys, formatProtoValue(structpb.NewListValue(k)))
			}
			for _, r := range d.GetKeySet().GetRanges() {
				keys = append(keys, "range:"+formatProtoValue(structpb.NewListValue(r.GetStartClosed()))+".."+
					formatProtoValue(structpb.NewListValue(r.GetEndClosed())))
			}
			sort.Strings(keys)
			ops = append(ops, fmt.Sprintf("mut:delete:%s:%s", d.GetTable(), strings.Join(keys, ",")))
		}
	}
	return ops
}

func keySetMatchesLease(ks *sppb.KeySet, ref store.LeaseRef) bool {
	if ks == nil {
		return false
	}
	for _, k := range ks.GetKeys() {
		vals := k.GetValues()
		if len(vals) >= 2 && vals[0].GetStringValue() == ref.Workspace && vals[1].GetStringValue() == ref.LeaseID {
			return true
		}
	}
	return false
}

func (a *abortFirstCommitInterceptor) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	switch r := req.(type) {
	case *sppb.BeginTransactionRequest:
		err := invoker(ctx, method, req, reply, cc, opts...)
		if err == nil {
			if tx, ok := reply.(*sppb.Transaction); ok && len(tx.GetId()) > 0 {
				var prev string
				if rw := r.GetOptions().GetReadWrite(); rw != nil && len(rw.GetMultiplexedSessionPreviousTransactionId()) > 0 {
					prev = hex.EncodeToString(rw.GetMultiplexedSessionPreviousTransactionId())
				}
				a.recordTxStart(hex.EncodeToString(tx.GetId()), prev)
			}
		}
		return err

	case *sppb.ExecuteSqlRequest:
		txID := hex.EncodeToString(r.GetTransaction().GetId())
		prev := txSelectorPrevID(r.GetTransaction())
		err := invoker(ctx, method, req, reply, cc, opts...)
		if err == nil {
			if rs, ok := reply.(*sppb.ResultSet); ok {
				if id := rs.GetMetadata().GetTransaction().GetId(); len(id) > 0 {
					txID = hex.EncodeToString(id)
				}
				a.recordTxStart(txID, prev)
				if op, markPack, isWrite := dmlWriteOp(r.GetSql(), r.GetParams()); isWrite &&
					rs.GetStats().GetRowCountExact() > 0 {
					a.recordTxWrite(txID, op, markPack)
				}
			}
		}
		return err

	case *sppb.ExecuteBatchDmlRequest:
		txID := hex.EncodeToString(r.GetTransaction().GetId())
		prev := txSelectorPrevID(r.GetTransaction())
		// Begun on its own, as a second try is, the transaction has an id
		// before this call, which may be the one that is canceled.
		for _, stmt := range r.GetStatements() {
			a.recordTxNode(txID, stmt.GetParams().GetFields()["node"].GetStringValue())
		}
		err := invoker(ctx, method, req, reply, cc, opts...)
		if err == nil {
			if resp, ok := reply.(*sppb.ExecuteBatchDmlResponse); ok {
				for _, rs := range resp.GetResultSets() {
					if id := rs.GetMetadata().GetTransaction().GetId(); len(id) > 0 {
						txID = hex.EncodeToString(id)
						break
					}
				}
				a.recordTxStart(txID, prev)
				for i, stmt := range r.GetStatements() {
					a.recordTxNode(txID, stmt.GetParams().GetFields()["node"].GetStringValue())
					if i < len(resp.GetResultSets()) && resp.GetResultSets()[i].GetStats().GetRowCountExact() > 0 {
						if op, markPack, isWrite := dmlWriteOp(stmt.GetSql(), stmt.GetParams()); isWrite {
							a.recordTxWrite(txID, op, markPack)
						}
					}
				}
			}
		} else {
			a.recordTxFailed(txID, err)
		}
		return err

	case *sppb.RollbackRequest:
		site := commitSiteFromStack()
		txID := hex.EncodeToString(r.GetTransactionId())
		a.mu.Lock()
		delete(a.renewing, goroutineID())
		tr := a.txs[txID]
		if site == "internal/store:(*Store).markOpenPack" && tr != nil && tr.markPack != "" {
			a.legalRollbacks = append(a.legalRollbacks, tr.markPack)
		} else if site != "internal/store:(*Store).Renew" || (tr == nil || !tr.canceled) {
			a.unexpectedRollbacks = append(a.unexpectedRollbacks, fmt.Sprintf("%s (tx=%s)", site, txID))
		}
		a.mu.Unlock()
		return invoker(ctx, method, req, reply, cc, opts...)

	case *sppb.CommitRequest:
		site := commitSiteFromStack()
		txTag := r.GetRequestOptions().GetTransactionTag()
		if txTag == "" {
			a.mu.Lock()
			a.untagged++
			a.mu.Unlock()
			return invoker(ctx, method, req, reply, cc, opts...)
		}
		txID := hex.EncodeToString(r.GetTransactionId())
		mutOps := mutationWriteOps(r.GetMutations())
		a.mu.Lock()
		delete(a.renewing, goroutineID())
		tr := a.txs[txID]
		var allOps []string
		var markPack string
		if tr != nil {
			allOps = append(allOps, tr.writes...)
			markPack = tr.markPack
		}
		allOps = append(allOps, mutOps...)
		sort.Strings(allOps)
		mutating := len(allOps) > 0
		opKey := strings.Join(allOps, "; ")

		callID := callContextID(ctx)

		shouldAbort := false
		if a.injectAbort && mutating && a.aborted[site] == nil {
			a.aborted[site] = &abortedCommit{
				txID:   txID,
				opKey:  opKey,
				tag:    txTag,
				callID: callID,
			}
			shouldAbort = true
		}
		a.mu.Unlock()

		if shouldAbort {
			// Release the emulator's single RW transaction lock without committing
			// so the client's retry does not block.
			if len(r.GetTransactionId()) > 0 {
				_ = invoker(ctx, "/google.spanner.v1.Spanner/Rollback", &sppb.RollbackRequest{
					Session:       r.GetSession(),
					TransactionId: r.GetTransactionId(),
				}, new(emptypb.Empty), cc)
			}
			st, err := status.New(codes.Aborted, "injected abort for "+site).WithDetails(&errdetails.RetryInfo{
				RetryDelay: durationpb.New(0),
			})
			if err != nil {
				return status.Error(codes.Aborted, "injected abort for "+site)
			}
			return st.Err()
		}

		err := invoker(ctx, method, req, reply, cc, opts...)
		if err == nil {
			if resp, ok := reply.(*sppb.CommitResponse); ok && resp.GetMultiplexedSessionRetry() == nil {
				a.mu.Lock()
				a.committed[site]++
				if mutating {
					a.mutatingCommitted[site]++
				}
				if site == "internal/store:(*Store).markClosedPack" && markPack != "" {
					a.closedPackCommitted[markPack] = true
				}
				if ab := a.aborted[site]; ab != nil && !ab.retried && mutating {
					sameCall := a.isRetryOfLocked(txID, ab.txID)
					if !sameCall && dmlFirstCommitSites[site] && ab.callID != 0 && callID == ab.callID {
						sameCall = true
					}
					if sameCall && opKey == ab.opKey {
						ab.retried = true
					} else {
						prev := ""
						if tr != nil {
							prev = tr.prevTxID
						}
						ab.later = append(ab.later, fmt.Sprintf("tx=%s prev=%s sameCall=%v op=%s", txID, prev, sameCall, opKey))
					}
				}
				a.mu.Unlock()
			}
		}
		return err
	}
	return invoker(ctx, method, req, reply, cc, opts...)
}

type interceptedStream struct {
	grpc.ClientStream
	ctx             context.Context
	ic              *abortFirstCommitInterceptor
	txID            string
	prevTxID        string
	pendingWriteOp  string
	pendingMarkPack string
	pendingIsWrite  bool
	recordedWrite   bool
}

func (s *interceptedStream) SendMsg(m any) error {
	switch r := m.(type) {
	case *sppb.ReadRequest:
		tag := r.GetRequestOptions().GetRequestTag()
		if r.GetTable() == "tr_lease" {
			var waitCh <-chan struct{}
			s.ic.mu.Lock()
			if tag == "fastpath-commit" && s.ic.commitGate != nil && keySetMatchesLease(r.GetKeySet(), s.ic.commitGate.ref) {
				waitCh = s.ic.commitGate.release
			} else if tag == "fastpath-mark-pack-done" && s.ic.markDoneGate != nil &&
				r.GetTransaction().GetSingleUse() != nil && keySetMatchesLease(r.GetKeySet(), s.ic.markDoneGate.ref) {
				waitCh = s.ic.markDoneGate.release
			}
			s.ic.mu.Unlock()
			if waitCh != nil {
				select {
				case <-waitCh:
				case <-s.ctx.Done():
					return s.ctx.Err()
				}
			}
		}
		if id := r.GetTransaction().GetId(); len(id) > 0 {
			s.txID = hex.EncodeToString(id)
			s.ic.checkRenewing(s.txID)
		}
		s.prevTxID = txSelectorPrevID(r.GetTransaction())

	case *sppb.ExecuteSqlRequest:
		if id := r.GetTransaction().GetId(); len(id) > 0 {
			s.txID = hex.EncodeToString(id)
		}
		s.prevTxID = txSelectorPrevID(r.GetTransaction())
		s.pendingWriteOp, s.pendingMarkPack, s.pendingIsWrite = dmlWriteOp(r.GetSql(), r.GetParams())
	}
	err := s.ClientStream.SendMsg(m)
	if err != nil {
		s.ic.recordTxFailed(s.txID, err)
	}
	return err
}

func (s *interceptedStream) RecvMsg(m any) error {
	err := s.ClientStream.RecvMsg(m)
	if err != nil {
		s.ic.recordTxFailed(s.txID, err)
		return err
	}
	if prs, ok := m.(*sppb.PartialResultSet); ok {
		if id := prs.GetMetadata().GetTransaction().GetId(); len(id) > 0 {
			s.txID = hex.EncodeToString(id)
			s.ic.recordTxStart(s.txID, s.prevTxID)
		}
		if s.pendingIsWrite && !s.recordedWrite && s.txID != "" {
			if len(prs.GetValues()) > 0 || prs.GetStats().GetRowCountExact() > 0 {
				s.ic.recordTxWrite(s.txID, s.pendingWriteOp, s.pendingMarkPack)
				s.recordedWrite = true
			}
		}
	}
	return nil
}

func (a *abortFirstCommitInterceptor) stream(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn,
	method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
	cs, err := streamer(ctx, desc, cc, method, opts...)
	if err != nil {
		a.recordReadFailed(err)
		return nil, err
	}
	return &interceptedStream{ClientStream: cs, ctx: ctx, ic: a}, nil
}

// checkCommitSiteInventory scans every non-test Go source file under fastpath/
// for Spanner transaction commit sites and fails if any site is missing from
// requestSites or operatorSites, or if either list names a site that no longer
// exists.
func checkCommitSiteInventory(t *testing.T, requestSites, operatorSites map[string]bool) {
	t.Helper()
	root := filepath.Join("..", "..")
	fset := token.NewFileSet()
	found := map[string]bool{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if d.IsDir() {
			switch rel {
			case ".git", "vendor", "testdata", "internal/store/storetest":
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(rel, ".go") || strings.HasSuffix(rel, "_test.go") {
			return nil
		}
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			return fmt.Errorf("parse %s: %w", rel, err)
		}
		importsSpanner := false
		for _, imp := range file.Imports {
			if strings.Trim(imp.Path.Value, `"`) == "cloud.google.com/go/spanner" {
				importsSpanner = true
				break
			}
		}
		if !importsSpanner {
			return nil
		}
		pkg := filepath.ToSlash(filepath.Dir(rel))
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Body == nil {
				continue
			}
			name := fn.Name.Name
			if fn.Recv != nil && len(fn.Recv.List) > 0 {
				recvType := fn.Recv.List[0].Type
				if star, ok := recvType.(*ast.StarExpr); ok {
					if ident, ok := star.X.(*ast.Ident); ok {
						name = "(*" + ident.Name + ")." + name
					}
				} else if ident, ok := recvType.(*ast.Ident); ok {
					name = "(" + ident.Name + ")." + name
				}
			}
			site := pkg + ":" + name
			if site == "internal/store:(*Store).conditional" || site == "internal/store:(*Store).holdTxn" {
				continue
			}
			var scan func(node ast.Node, inTxn int)
			scan = func(node ast.Node, inTxn int) {
				if node == nil {
					return
				}
				if call, ok := node.(*ast.CallExpr); ok {
					if sel, ok := call.Fun.(*ast.SelectorExpr); ok {
						switch sel.Sel.Name {
						case "ReadWriteTransaction", "ReadWriteTransactionWithOptions":
							found[site] = true
							for _, arg := range call.Args {
								scan(arg, inTxn+1)
							}
							return
						case "BatchWrite", "PartitionedUpdate", "PartitionedUpdateWithOptions",
							"conditional", "holdTxn":
							found[site] = true
						case "Apply", "ApplyAtLeastOnce":
							if inTxn == 0 {
								found[site] = true
							}
						}
					}
				}
				ast.Inspect(node, func(child ast.Node) bool {
					if child == nil || child == node {
						return true
					}
					if _, isCall := child.(*ast.CallExpr); isCall {
						scan(child, inTxn)
						return false
					}
					return true
				})
			}
			scan(fn.Body, 0)
		}
		return nil
	})
	if err != nil {
		t.Fatalf("scan fastpath commit sites: %v", err)
	}
	for site := range found {
		if !requestSites[site] && !operatorSites[site] {
			t.Fatalf("unlisted Spanner commit site %s; add it to the abort test inventory", site)
		}
	}
	for site := range requestSites {
		if !found[site] {
			t.Fatalf("listed request commit site %s was not found in fastpath/", site)
		}
	}
	for site := range operatorSites {
		if !found[site] {
			t.Fatalf("listed operator commit site %s was not found in fastpath/", site)
		}
	}
}

// goldenFullVector is one entry from fastpath/testdata/full_records_v1.json.
type goldenFullVector struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Charge int64  `json:"charge"`
	Record string `json:"record"`
}

func loadGoldenVector(t *testing.T, name string) goldenFullVector {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "full_records_v1.json"))
	if err != nil {
		t.Fatalf("read full_records_v1.json: %v", err)
	}
	var all []goldenFullVector
	if err := json.Unmarshal(raw, &all); err != nil {
		t.Fatalf("decode full_records_v1.json: %v", err)
	}
	for _, v := range all {
		if v.Name == name {
			return v
		}
	}
	t.Fatalf("golden vector %q not found in full_records_v1.json", name)
	return goldenFullVector{}
}

// prepareMarkedVector adapts a golden vector from full_records_v1.json into
// an open marked gwauth.AuthorizationRow, gwauth.ReservationRow, and its
// matching settle full record JSON carrying the live envelope and end of life.
func prepareMarkedVector(t *testing.T, v goldenFullVector, leaseID, envelope string, endOfLife time.Time) (
	authRow gwauth.AuthorizationRow, resRow gwauth.ReservationRow, fullRecord []byte,
) {
	t.Helper()
	eolText := gwauth.EndOfLifeText(endOfLife)
	// Insert lease_mark into the inner escaped authorization payload, matching
	// fastpath/internal/auditor/settlerows_test.go.
	markedRec := strings.Replace(v.Record, `\"model_id\":`, `\"lease_mark\":\"settle\",\"model_id\":`, 1)
	markedRec = strings.ReplaceAll(markedRec, "ENVELOPE", envelope)
	markedRec = strings.ReplaceAll(markedRec, "2026-10-14T14:00:00Z", eolText)

	var top struct {
		AuthorizationID string `json:"authorization_id"`
		WorkspaceID     string `json:"workspace_id"`
		KeyHash         string `json:"key_hash"`
		ReservationID   string `json:"reservation_id"`
		Estimate        int64  `json:"estimate"`
		UsageType       string `json:"usage_type"`
		Authorization   struct {
			Payload string `json:"payload"`
		} `json:"authorization"`
	}
	if err := json.Unmarshal([]byte(markedRec), &top); err != nil {
		t.Fatalf("decode prepared vector %s: %v", v.Name, err)
	}

	var payload map[string]any
	dec := json.NewDecoder(strings.NewReader(top.Authorization.Payload))
	dec.UseNumber()
	if err := dec.Decode(&payload); err != nil {
		t.Fatalf("decode authorization payload of %s: %v", v.Name, err)
	}
	payload["settled"] = false
	for _, f := range []string{
		"finalization_outcome", "finalized_cost_microdollars", "finalized_usage_type",
		"finalized_generation_id", "finalized_model_id", "finalized_provider",
		"finalized_region", "finalized_input_tokens", "finalized_output_tokens",
		"finalized_reasoning_tokens", "finalized_cached_input_tokens", "gateway_request_id",
	} {
		payload[f] = nil
	}
	openPayload, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("encode open payload of %s: %v", v.Name, err)
	}
	str := func(k string) string {
		s, _ := payload[k].(string)
		return s
	}
	createdAt, err := time.Parse(time.RFC3339Nano, str("created_at"))
	if err != nil {
		t.Fatalf("parse created_at of %s: %v", v.Name, err)
	}
	nonce := str("invocation_nonce")
	idemKey := str("idempotency_key")
	fingerprint := str("idempotency_fingerprint")
	authRow = gwauth.AuthorizationRow{
		AuthorizationID:        top.AuthorizationID,
		WorkspaceID:            top.WorkspaceID,
		KeyHash:                top.KeyHash,
		ReservationID:          top.ReservationID,
		ModelID:                str("model_id"),
		Provider:               str("provider"),
		UsageType:              top.UsageType,
		EstimatedMicrodollars:  top.Estimate,
		CreatedAt:              createdAt,
		Payload:                string(openPayload),
		IdempotencyFingerprint: fingerprint,
		StageDBootKid:          str("stage_d_boot_kid"),
		InvocationNonce:        &nonce,
		LeaseID:                leaseID,
		LeaseMark:              marks.Settles,
	}
	resRow = gwauth.ReservationRow{
		ReservationID:          top.ReservationID,
		WorkspaceID:            top.WorkspaceID,
		KeyHash:                top.KeyHash,
		HoldUsageType:          top.UsageType,
		AuthorizationID:        top.AuthorizationID,
		IdempotencyScope:       gwauth.ScopeOf(top.WorkspaceID, top.KeyHash, idemKey),
		IdempotencyFingerprint: fingerprint,
		ExpiresAt:              createdAt.Add(2 * time.Hour),
	}
	return authRow, resRow, []byte(markedRec)
}

func admissionForVector(t *testing.T, v goldenFullVector) (estimate int64, admission string) {
	t.Helper()
	var top struct {
		AuthorizationID string `json:"authorization_id"`
		WorkspaceID     string `json:"workspace_id"`
		KeyHash         string `json:"key_hash"`
		ReservationID   string `json:"reservation_id"`
		Estimate        int64  `json:"estimate"`
		Authorization   struct {
			Payload string `json:"payload"`
		} `json:"authorization"`
	}
	if err := json.Unmarshal([]byte(v.Record), &top); err != nil {
		t.Fatalf("decode vector %s: %v", v.Name, err)
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(top.Authorization.Payload), &payload); err != nil {
		t.Fatalf("decode vector payload %s: %v", v.Name, err)
	}
	idemKey, _ := payload["idempotency_key"].(string)
	fingerprint, _ := payload["idempotency_fingerprint"].(string)
	scope := gwauth.ScopeOf(top.WorkspaceID, top.KeyHash, idemKey)
	return top.Estimate, marks.Admission(top.AuthorizationID, top.ReservationID, scope, fingerprint, top.Estimate)
}

type normalizedWinner struct {
	Auth     string
	Kind     string
	Charge   int64
	Estimate int64
	Origin   string
	Digest   string
}

type tableSnapshot struct {
	rows    map[string][]string
	winners []normalizedWinner
}

func snapshotDatabase(t *testing.T, ctx context.Context, db *spanner.Client, s *store.Store,
	refs []store.LeaseRef, replacements [][2]string, digestLabels map[string]string) tableSnapshot {
	t.Helper()

	// Discover every table in the schema so no table can be omitted silently.
	var tables []string
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT table_name FROM information_schema.tables WHERE table_schema = '' ORDER BY table_name",
	}).Do(func(row *spanner.Row) error {
		var name string
		if err := row.Column(0, &name); err != nil {
			return err
		}
		tables = append(tables, name)
		return nil
	}); err != nil {
		t.Fatalf("list schema tables: %v", err)
	}
	if len(tables) == 0 {
		t.Fatal("information_schema.tables returned no tables")
	}

	replace := func(in string) string {
		for _, pair := range replacements {
			if pair[0] != "" {
				in = strings.ReplaceAll(in, pair[0], pair[1])
			}
		}
		return in
	}

	// Columns whose values are timing-dependent versions, sequences, or
	// envelope-derived drain record IDs.
	ignoredCols := map[string]map[string]bool{
		"tr_lease": {
			"commit_version":   true,
			"applied_seq":      true,
			"last_tick":        true,
			"holds_listed_seq": true,
			"boundary_seq":     true,
		},
		"tr_lease_drain": {
			"record_id":          true,
			"snapshot_owner_seq": true,
		},
	}

	// Deterministic window and fixture timestamps stay literal so wrong window
	// assignment is never masked by a placeholder.
	exactTSCols := map[string]map[string]bool{
		"tr_key_limit": {
			"day_start":   true,
			"week_start":  true,
			"month_start": true,
		},
		"tr_settle_followup": {
			"window_start": true,
			"called_at":    true,
		},
		"tr_generation": {
			"created_at": true,
		},
		"tr_gateway_authorization": {
			"created_at": true,
		},
		"tr_reservation": {
			"expires_at": true,
		},
	}

	snap := tableSnapshot{rows: map[string][]string{}}
	for _, tbl := range tables {
		if tbl == "tr_lease_winners" {
			// Flatten winners across packs because commit batching and empty
			// tick packs vary in commit_version between runs.
			for _, ref := range refs {
				packs, _, err := s.LoadWinners(ctx, ref)
				if err != nil {
					t.Fatalf("load winners for snapshot of %v: %v", ref, err)
				}
				for _, p := range packs {
					if !p.WorkDoneAt.Valid {
						t.Fatalf("pack %d of %v is not marked done", p.CommitVersion, ref)
					}
					for _, w := range p.Winners {
						digest, est, origin, err := store.SettleWork(w.Work)
						if err != nil && w.Kind == "settle" {
							t.Fatalf("decode settle work of %s: %v", w.AuthorizationID, err)
						}
						dLabel := ""
						if len(digest) > 0 {
							dLabel = digestLabels[hex.EncodeToString(digest)]
							if dLabel == "" {
								dLabel = hex.EncodeToString(digest)
							}
						}
						snap.winners = append(snap.winners, normalizedWinner{
							Auth:     replace(w.AuthorizationID),
							Kind:     w.Kind,
							Charge:   w.Charge,
							Estimate: est,
							Origin:   origin.Origin,
							Digest:   dLabel,
						})
					}
				}
			}
			sort.Slice(snap.winners, func(i, j int) bool {
				return snap.winners[i].Auth < snap.winners[j].Auth
			})
			continue
		}

		var rows []string
		if err := db.Single().Query(ctx, spanner.Statement{SQL: "SELECT * FROM " + tbl}).Do(func(row *spanner.Row) error {
			parts := make([]string, row.Size())
			for i := 0; i < row.Size(); i++ {
				col := row.ColumnName(i)
				var gv spanner.GenericColumnValue
				if err := row.Column(i, &gv); err != nil {
					return err
				}
				var val string
				_, isNull := gv.Value.GetKind().(*structpb.Value_NullValue)
				switch {
				case ignoredCols[tbl][col]:
					if isNull {
						val = "NULL"
					} else {
						val = "<ver>"
					}
				case isNull:
					val = "NULL"
				case gv.Type.GetCode() == sppb.TypeCode_TIMESTAMP:
					if exactTSCols[tbl][col] {
						ts, err := time.Parse(time.RFC3339Nano, gv.Value.GetStringValue())
						if err != nil {
							return fmt.Errorf("parse %s.%s timestamp %q: %w", tbl, col, gv.Value.GetStringValue(), err)
						}
						val = ts.UTC().Format(time.RFC3339Nano)
					} else {
						// Keep NULL vs non-NULL so missing timestamps still fail.
						val = "<ts>"
					}
				case gv.Type.GetCode() == sppb.TypeCode_BYTES:
					raw, err := base64.StdEncoding.DecodeString(gv.Value.GetStringValue())
					if err != nil {
						return err
					}
					if label, ok := digestLabels[hex.EncodeToString(raw)]; ok {
						val = label
					} else {
						val = replace(string(raw))
					}
				case gv.Type.GetCode() == sppb.TypeCode_ARRAY:
					var elems []string
					for _, item := range gv.Value.GetListValue().GetValues() {
						elems = append(elems, replace(item.GetStringValue()))
					}
					val = "[" + strings.Join(elems, ",") + "]"
				case gv.Type.GetCode() == sppb.TypeCode_BOOL:
					val = strconv.FormatBool(gv.Value.GetBoolValue())
				case gv.Type.GetCode() == sppb.TypeCode_FLOAT64:
					val = strconv.FormatFloat(gv.Value.GetNumberValue(), 'g', -1, 64)
				default:
					val = replace(gv.Value.GetStringValue())
				}
				parts[i] = col + "=" + val
			}
			rows = append(rows, strings.Join(parts, " | "))
			return nil
		}); err != nil {
			t.Fatalf("snapshot table %s: %v", tbl, err)
		}
		sort.Strings(rows)
		snap.rows[tbl] = rows
	}
	return snap
}

type expectedVectorRows struct {
	AuthorizationID string `json:"authorization_id"`
	ReservationID   string `json:"reservation_id"`
	KeyHash         string `json:"key_hash"`
	Charge          int64  `json:"charge"`
	Generation      struct {
		ID          string `json:"generation_id"`
		WorkspaceID string `json:"workspace_id"`
		KeyHash     string `json:"key_hash"`
		CreatedAt   string `json:"created_at"`
		Payload     string `json:"payload"`
	} `json:"generation"`
	Activity struct {
		Shard     int64  `json:"shard"`
		EventID   string `json:"event_id"`
		EventKind string `json:"event_kind"`
		Payload   string `json:"payload"`
	} `json:"activity"`
	Benchmark struct {
		Shard   int64  `json:"shard"`
		EventID string `json:"event_id"`
		Payload string `json:"payload"`
	} `json:"benchmark"`
}

func expectedSettledPayload(t *testing.T, payload string, createdAt time.Time) string {
	t.Helper()
	tree, err := pyjson.Decode([]byte(payload))
	if err != nil {
		t.Fatalf("decode vector payload: %v", err)
	}
	members, ok := tree.(pyjson.Object)
	if !ok {
		t.Fatalf("vector payload is not a JSON object")
	}
	idx := slices.IndexFunc(members, func(m pyjson.Member) bool { return m.Key == "created_at" })
	if idx < 0 {
		t.Fatalf("vector payload missing created_at")
	}
	members[idx].Value = pyjson.ISOFormat(createdAt.UTC().Truncate(time.Microsecond))
	out, err := pyjson.Canonical(members)
	if err != nil {
		t.Fatalf("encode canonical payload: %v", err)
	}
	return string(out)
}

func decodeExpectedVectorRows(t *testing.T, v goldenFullVector) expectedVectorRows {
	t.Helper()
	var out expectedVectorRows
	if err := json.Unmarshal([]byte(v.Record), &out); err != nil {
		t.Fatalf("decode expected rows of %s: %v", v.Name, err)
	}
	return out
}

type abortBooksExpectation struct {
	label        string
	wsMain       string
	wsRevoke     string
	keyHash      string
	refMain      store.LeaseRef
	refRevoke    store.LeaseRef
	bookAt       time.Time
	envLive      frontdoor.Envelope
	envDrain     frontdoor.Envelope
	envRefund    frontdoor.Envelope
	envStream    frontdoor.Envelope
	envShortfall frontdoor.Envelope
	envRev1      frontdoor.Envelope
	envRev2      frontdoor.Envelope
	fullLive     []byte
	fullDrain    []byte
	fullShort    []byte
	streamHash   [32]byte
	streamBasis  []byte
	vecLive      expectedVectorRows
	vecDrain     expectedVectorRows
	auth3ID      string
	res3ID       string
}

// verifyAbortBooks checks every accounting table by typed column reads against
// expected numbers independently for one run. It returns the stream reap body
// and its SHA-256 digest so snapshot comparison can normalize the tick time.
func verifyAbortBooks(t *testing.T, ctx context.Context, db *spanner.Client, s *store.Store,
	exp abortBooksExpectation) (reapBody []byte, reapDigest [32]byte) {
	t.Helper()
	const (
		mainTotalUsage int64 = 850
		mainGranted    int64 = 2500
		mainShortfall  int64 = 40
		mainReturned   int64 = 1690
		keyUsageTotal  int64 = 400
	)
	wantDay, wantWeek, wantMonth := keywindow.Floors(exp.bookAt)

	// Check credit balance rows by typed columns.
	type creditRow struct {
		credits, usage, reserved int64
		inDebt                   bool
	}
	gotCredits := map[string]creditRow{}
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT workspace_id, shard, total_credits, total_usage, reserved, COALESCE(in_debt, FALSE) FROM tr_credit_balance",
	}).Do(func(row *spanner.Row) error {
		var ws string
		var shard int64
		var c creditRow
		if err := row.Columns(&ws, &shard, &c.credits, &c.usage, &c.reserved, &c.inDebt); err != nil {
			return err
		}
		if shard != 0 {
			return fmt.Errorf("%s: unexpected credit shard %d for %s", exp.label, shard, ws)
		}
		gotCredits[ws] = c
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_credit_balance: %v", exp.label, err)
	}
	wantCredits := map[string]creditRow{
		exp.wsMain:   {credits: 100_000, usage: mainTotalUsage, reserved: 0, inDebt: false},
		exp.wsRevoke: {credits: 10_000, usage: 0, reserved: 0, inDebt: false},
	}
	if !reflect.DeepEqual(gotCredits, wantCredits) {
		t.Fatalf("%s: tr_credit_balance = %+v, want %+v", exp.label, gotCredits, wantCredits)
	}

	// Check key counter rows and exact UTC window starts by typed columns.
	keyRows := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT key_hash, shard, usage, byok_usage, reserved,
		             day_usage, day_start, week_usage, week_start, month_usage, month_start
		        FROM tr_key_limit`,
	}).Do(func(row *spanner.Row) error {
		keyRows++
		var kh string
		var shard, usage, byok, reserved, dayU, weekU, monthU int64
		var dayS, weekS, monthS spanner.NullTime
		if err := row.Columns(&kh, &shard, &usage, &byok, &reserved, &dayU, &dayS, &weekU, &weekS, &monthU, &monthS); err != nil {
			return err
		}
		if kh != exp.keyHash || shard != 0 {
			return fmt.Errorf("unexpected key row (%s, %d)", kh, shard)
		}
		if usage != keyUsageTotal || byok != 0 || reserved != 0 {
			return fmt.Errorf("key lifetime counters = (usage=%d byok=%d reserved=%d), want (%d, 0, 0)",
				usage, byok, reserved, keyUsageTotal)
		}
		if dayU != keyUsageTotal || weekU != keyUsageTotal || monthU != keyUsageTotal {
			return fmt.Errorf("key window usage = (day=%d week=%d month=%d), want all %d",
				dayU, weekU, monthU, keyUsageTotal)
		}
		if !dayS.Valid || !dayS.Time.UTC().Equal(wantDay) ||
			!weekS.Valid || !weekS.Time.UTC().Equal(wantWeek) ||
			!monthS.Valid || !monthS.Time.UTC().Equal(wantMonth) {
			return fmt.Errorf("key window starts = (day=%v week=%v month=%v), want (%v, %v, %v)",
				dayS, weekS, monthS, wantDay, wantWeek, wantMonth)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_key_limit: %v", exp.label, err)
	}
	if keyRows != 1 {
		t.Fatalf("%s: tr_key_limit row count = %d, want 1", exp.label, keyRows)
	}

	// Run store book-integrity checks and booked totals on both workspaces.
	for _, wsCheck := range []struct {
		ws     string
		booked int64
	}{
		{exp.wsMain, mainTotalUsage},
		{exp.wsRevoke, 0},
	} {
		for _, chk := range []struct {
			name string
			fn   func(context.Context, string) ([]string, error)
		}{
			{"CheckIdentity", s.CheckIdentity},
			{"CheckBookedUsage", s.CheckBookedUsage},
			{"CheckWinners", s.CheckWinners},
			{"CheckHolds", s.CheckHolds},
		} {
			problems, err := chk.fn(ctx, wsCheck.ws)
			if err != nil {
				t.Fatalf("%s: %s(%s): %v", exp.label, chk.name, wsCheck.ws, err)
			}
			if len(problems) > 0 {
				t.Fatalf("%s: %s(%s) reported problems: %v", exp.label, chk.name, wsCheck.ws, problems)
			}
		}
		booked, err := s.Booked(ctx, wsCheck.ws)
		if err != nil {
			t.Fatalf("%s: Booked(%s): %v", exp.label, wsCheck.ws, err)
		}
		if booked != wsCheck.booked {
			t.Fatalf("%s: Booked(%s) = %d, want %d", exp.label, wsCheck.ws, booked, wsCheck.booked)
		}
	}

	// Verify open holds, staged records, and quarantine are all empty.
	for _, emptyTable := range []string{"tr_lease_hold", "tr_lease_staged", "tr_lease_quarantine"} {
		var n int64
		if err := db.Single().Query(ctx, spanner.Statement{
			SQL: "SELECT COUNT(*) FROM " + emptyTable,
		}).Do(func(row *spanner.Row) error { return row.Column(0, &n) }); err != nil {
			t.Fatalf("%s: count %s: %v", exp.label, emptyTable, err)
		}
		if n != 0 {
			t.Fatalf("%s: %s row count = %d, want 0", exp.label, emptyTable, n)
		}
	}

	// Verify both lease rows by typed columns.
	type leaseCheckRow struct {
		state, closeKind, drainedBy string
		revoked                     bool
		granted, alloc, consumed    int64
		returned, shortfall, raised int64
		faultUsage                  int64
		auditFault, gap             spanner.NullInt64
		retireAt                    spanner.NullTime
	}
	gotLeases := map[store.LeaseRef]leaseCheckRow{}
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT workspace_id, lease_id, state, COALESCE(close_kind, ''), COALESCE(drained_by, ''), revoked,
		             granted, allocation, consumed, returned, shortfall_total, door_raised, fault_usage,
		             audit_fault_seq, gap_seq, retire_at
		        FROM tr_lease`,
	}).Do(func(row *spanner.Row) error {
		var ref store.LeaseRef
		var l leaseCheckRow
		if err := row.Columns(&ref.Workspace, &ref.LeaseID, &l.state, &l.closeKind, &l.drainedBy, &l.revoked,
			&l.granted, &l.alloc, &l.consumed, &l.returned, &l.shortfall, &l.raised, &l.faultUsage,
			&l.auditFault, &l.gap, &l.retireAt); err != nil {
			return err
		}
		gotLeases[ref] = l
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_lease: %v", exp.label, err)
	}
	if len(gotLeases) != 2 {
		t.Fatalf("%s: tr_lease count = %d, want 2", exp.label, len(gotLeases))
	}
	lm, ok := gotLeases[exp.refMain]
	if !ok {
		t.Fatalf("%s: main lease %v missing", exp.label, exp.refMain)
	}
	if lm.state != "closed" || lm.closeKind != "auditor" || lm.drainedBy != "owner" || lm.revoked ||
		lm.granted != mainGranted || lm.shortfall != mainShortfall || lm.raised != 0 ||
		lm.consumed != mainTotalUsage || lm.alloc != mainTotalUsage || lm.returned != mainReturned ||
		lm.faultUsage != 0 || lm.auditFault.Valid || lm.gap.Valid || !lm.retireAt.Valid {
		t.Fatalf("%s: main lease row = %+v, want closed/retired with consumed=%d shortfall=%d returned=%d",
			exp.label, lm, mainTotalUsage, mainShortfall, mainReturned)
	}
	lr, ok := gotLeases[exp.refRevoke]
	if !ok {
		t.Fatalf("%s: revoke lease %v missing", exp.label, exp.refRevoke)
	}
	if lr.state != "closed" || lr.closeKind != "auditor" || lr.drainedBy != "auditor" || !lr.revoked ||
		lr.consumed != 0 || lr.alloc != 0 || lr.returned != lr.granted || lr.shortfall != 0 || lr.raised != 0 ||
		lr.faultUsage != 0 || lr.auditFault.Valid || lr.gap.Valid || !lr.retireAt.Valid {
		t.Fatalf("%s: revoke lease row = %+v, want closed/retired/revoked with consumed=0", exp.label, lr)
	}

	// Read and verify the stream reap record and drain row so we know its digest.
	type leaseRecordRow struct {
		ref     store.LeaseRef
		outcome string
		cost    spanner.NullInt64
		digest  []byte
		boot    []byte
		body    []byte
	}
	gotLeaseRecs := map[string]map[string]leaseRecordRow{}
	totalLeaseRecs := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT authorization_id, kind, workspace_id, lease_id, outcome, cost, winner_digest, boot_binding, body FROM tr_lease_record",
	}).Do(func(row *spanner.Row) error {
		var auth, kind string
		var r leaseRecordRow
		if err := row.Columns(&auth, &kind, &r.ref.Workspace, &r.ref.LeaseID, &r.outcome, &r.cost, &r.digest, &r.boot, &r.body); err != nil {
			return err
		}
		totalLeaseRecs++
		if gotLeaseRecs[auth] == nil {
			gotLeaseRecs[auth] = map[string]leaseRecordRow{}
		}
		gotLeaseRecs[auth][kind] = r
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_lease_record: %v", exp.label, err)
	}
	if totalLeaseRecs != 11 {
		t.Fatalf("%s: tr_lease_record count = %d, want 11", exp.label, totalLeaseRecs)
	}

	dLive := sha256.Sum256(exp.fullLive)
	dDrain := sha256.Sum256(exp.fullDrain)
	dShort := sha256.Sum256(exp.fullShort)
	bootBytes := []byte("boot-vec-1")

	checkStagedPair := func(auth string, ref store.LeaseRef, outcome string, cost int64, wantDigest []byte, wantBody []byte) {
		t.Helper()
		kinds := gotLeaseRecs[auth]
		if len(kinds) != 2 {
			t.Fatalf("%s: tr_lease_record for %s has %d kinds, want 2", exp.label, auth, len(kinds))
		}
		for _, kind := range []string{"generation", "activity"} {
			r, ok := kinds[kind]
			if !ok {
				t.Fatalf("%s: tr_lease_record missing (%s, %s)", exp.label, auth, kind)
			}
			if r.ref != ref || r.outcome != outcome || !r.cost.Valid || r.cost.Int64 != cost ||
				!bytes.Equal(r.digest, wantDigest) || !bytes.Equal(r.boot, bootBytes) || !bytes.Equal(r.body, wantBody) {
				t.Fatalf("%s: tr_lease_record (%s, %s) mismatch: outcome=%s cost=%v digest=%x boot=%q",
					exp.label, auth, kind, r.outcome, r.cost, r.digest, string(r.boot))
			}
		}
	}
	checkStagedPair(exp.envLive.Auth, exp.refMain, "settled", 200, dLive[:], exp.fullLive)
	checkStagedPair(exp.envDrain.Auth, exp.refMain, "settled", 200, dDrain[:], exp.fullDrain)
	checkStagedPair(exp.envShortfall.Auth, exp.refMain, "settled", 300, dShort[:], exp.fullShort)

	// Verify stream reap generation and activity records and parse the reap JSON.
	reapKinds := gotLeaseRecs[exp.envStream.Auth]
	if len(reapKinds) != 2 {
		t.Fatalf("%s: tr_lease_record for stream %s has %d kinds, want 2", exp.label, exp.envStream.Auth, len(reapKinds))
	}
	reapGen, ok := reapKinds["generation"]
	if !ok {
		t.Fatalf("%s: missing generation record for reaped stream %s", exp.label, exp.envStream.Auth)
	}
	reapBody = reapGen.body
	reapDigest = sha256.Sum256(reapBody)
	checkStagedPair(exp.envStream.Auth, exp.refMain, "reaped_snapshot", 150, reapDigest[:], reapBody)
	var parsedReap struct {
		V          int       `json:"v"`
		Lease      string    `json:"lease"`
		Auth       string    `json:"a"`
		Estimate   int64     `json:"est"`
		Charge     int64     `json:"charge"`
		At         time.Time `json:"at"`
		GatewaySeq int64     `json:"gseq"`
		Hash       []byte    `json:"hash"`
		OwnerSeq   int64     `json:"snap"`
		Basis      []byte    `json:"basis"`
		Boot       []byte    `json:"boot"`
	}
	if err := json.Unmarshal(reapBody, &parsedReap); err != nil {
		t.Fatalf("%s: decode reap record body: %v", exp.label, err)
	}
	if parsedReap.V != 1 || parsedReap.Lease != exp.refMain.LeaseID || parsedReap.Auth != exp.envStream.Auth ||
		parsedReap.Estimate != 200 || parsedReap.Charge != 150 || parsedReap.At.IsZero() ||
		parsedReap.GatewaySeq != 1 || !bytes.Equal(parsedReap.Hash, exp.streamHash[:]) ||
		parsedReap.OwnerSeq < 1 || !bytes.Equal(parsedReap.Basis, exp.streamBasis) ||
		!bytes.Equal(parsedReap.Boot, bootBytes) {
		t.Fatalf("%s: reap record body mismatch: %+v", exp.label, parsedReap)
	}

	// Verify drain row snapshot_owner_seq agrees with reap record OwnerSeq.
	var drainSnapSeq spanner.NullInt64
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT snapshot_owner_seq FROM tr_lease_drain
		       WHERE workspace_id = @w AND lease_id = @l AND authorization_id = @a AND kind = 'reap'`,
		Params: map[string]any{"w": exp.refMain.Workspace, "l": exp.refMain.LeaseID, "a": exp.envStream.Auth},
	}).Do(func(row *spanner.Row) error {
		return row.Column(0, &drainSnapSeq)
	}); err != nil {
		t.Fatalf("%s: read reap drain row: %v", exp.label, err)
	}
	if !drainSnapSeq.Valid || drainSnapSeq.Int64 != parsedReap.OwnerSeq {
		t.Fatalf("%s: reap drain snapshot_owner_seq = %+v, want %d", exp.label, drainSnapSeq, parsedReap.OwnerSeq)
	}

	// Verify disposition records for all three refunds.
	for _, rf := range []struct {
		auth string
		ref  store.LeaseRef
	}{
		{exp.envRefund.Auth, exp.refMain},
		{exp.envRev1.Auth, exp.refRevoke},
		{exp.envRev2.Auth, exp.refRevoke},
	} {
		kinds := gotLeaseRecs[rf.auth]
		if len(kinds) != 1 {
			t.Fatalf("%s: refund %s has %d record kinds, want 1", exp.label, rf.auth, len(kinds))
		}
		r, ok := kinds["disposition"]
		if !ok || r.ref != rf.ref || r.outcome != "refunded" || !r.cost.Valid || r.cost.Int64 != 0 ||
			len(r.digest) != 0 || !bytes.Equal(r.boot, bootBytes) {
			t.Fatalf("%s: refund disposition record for %s mismatch: %+v", exp.label, rf.auth, r)
		}
		var disp auditor.DispositionRecord
		if err := json.Unmarshal(r.body, &disp); err != nil {
			t.Fatalf("%s: decode disposition body for %s: %v", exp.label, rf.auth, err)
		}
		if disp.V != 1 || disp.Auth != rf.auth || disp.Outcome != "refunded" || !bytes.Equal(disp.Boot, bootBytes) {
			t.Fatalf("%s: disposition JSON for %s = %+v", exp.label, rf.auth, disp)
		}
	}

	// Verify exact winners and dispositions across both leases.
	type wantWinner struct {
		ref      store.LeaseRef
		kind     string
		outcome  string
		charge   int64
		estimate int64
		origin   string
		digest   []byte
		snapSeq  int64
	}
	wantWinners := map[string]wantWinner{
		exp.envLive.Auth:      {ref: exp.refMain, kind: "settle", outcome: "settled", charge: 200, estimate: 1000, origin: "older", digest: dLive[:]},
		exp.envDrain.Auth:     {ref: exp.refMain, kind: "settle", outcome: "settled", charge: 200, estimate: 1000, origin: "async_v1", digest: dDrain[:]},
		exp.envRefund.Auth:    {ref: exp.refMain, kind: "refund", outcome: "refunded", charge: 0},
		exp.envStream.Auth:    {ref: exp.refMain, kind: "reap", outcome: "reaped_snapshot", charge: 150, digest: reapDigest[:], snapSeq: parsedReap.OwnerSeq},
		exp.envShortfall.Auth: {ref: exp.refMain, kind: "settle", outcome: "settled", charge: 300, estimate: 100, digest: dShort[:]},
		exp.envRev1.Auth:      {ref: exp.refRevoke, kind: "refund", outcome: "refunded", charge: 0},
		exp.envRev2.Auth:      {ref: exp.refRevoke, kind: "refund", outcome: "refunded", charge: 0},
	}
	seenWinners := map[string]int{}
	for _, ref := range []store.LeaseRef{exp.refMain, exp.refRevoke} {
		packs, _, err := s.LoadWinners(ctx, ref)
		if err != nil {
			t.Fatalf("%s: LoadWinners(%v): %v", exp.label, ref, err)
		}
		for _, p := range packs {
			if !p.WorkDoneAt.Valid {
				t.Fatalf("%s: pack %d of %v is not marked done", exp.label, p.CommitVersion, ref)
			}
			for _, w := range p.Winners {
				seenWinners[w.AuthorizationID]++
				want, ok := wantWinners[w.AuthorizationID]
				if !ok || want.ref != ref {
					t.Fatalf("%s: unexpected winner %+v on %v", exp.label, w, ref)
				}
				if w.Kind != want.kind || w.Charge != want.charge {
					t.Fatalf("%s: winner %s = (%s, %d), want (%s, %d)",
						exp.label, w.AuthorizationID, w.Kind, w.Charge, want.kind, want.charge)
				}
				digest, est, origin, err := store.SettleWork(w.Work)
				if w.Kind == "settle" {
					if err != nil || !bytes.Equal(digest, want.digest) || est != want.estimate || origin.Origin != want.origin {
						t.Fatalf("%s: settle winner %s work = (est=%d origin=%q err=%v), want (est=%d origin=%q)",
							exp.label, w.AuthorizationID, est, origin.Origin, err, want.estimate, want.origin)
					}
				} else if w.Kind == "reap" && !bytes.Equal(digest, want.digest) {
					t.Fatalf("%s: reap winner %s digest = %x, want %x", exp.label, w.AuthorizationID, digest, want.digest)
				}
			}
		}
	}
	if len(seenWinners) != len(wantWinners) {
		t.Fatalf("%s: winner count = %d, want %d: %v", exp.label, len(seenWinners), len(wantWinners), seenWinners)
	}
	for auth, n := range seenWinners {
		if n != 1 {
			t.Fatalf("%s: authorization %s won %d times, want 1", exp.label, auth, n)
		}
		want := wantWinners[auth]
		d, err := s.Disposition(ctx, auth)
		if err != nil {
			t.Fatalf("%s: Disposition(%s): %v", exp.label, auth, err)
		}
		if d.Outcome != want.outcome || !d.Cost.Valid || d.Cost.Int64 != want.charge || !bytes.Equal(d.Digest, want.digest) {
			t.Fatalf("%s: Disposition(%s) = %+v, want outcome=%s cost=%d digest=%x",
				exp.label, auth, d, want.outcome, want.charge, want.digest)
		}
		if want.snapSeq > 0 && (!d.SnapshotSeq.Valid || d.SnapshotSeq.Int64 != want.snapSeq) {
			t.Fatalf("%s: Disposition(%s) snapshot_seq = %+v, want %d", exp.label, auth, d.SnapshotSeq, want.snapSeq)
		}
	}

	// Verify tr_gateway_authorization and tr_reservation rows by typed columns.
	type authCheck struct {
		outcome string
		cost    int64
		mark    spanner.NullString
		origins []string
	}
	wantAuths := map[string]authCheck{
		exp.vecLive.AuthorizationID:  {outcome: "settled", cost: 200, mark: spanner.NullString{StringVal: marks.Settles, Valid: true}, origins: []string{"older"}},
		exp.vecDrain.AuthorizationID: {outcome: "settled", cost: 200, mark: spanner.NullString{StringVal: marks.Settles, Valid: true}, origins: []string{"async_v1"}},
		exp.auth3ID:                  {outcome: "refunded", cost: 0},
	}
	gotAuthCount := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT authorization_id, settled, finalization_outcome, finalized_cost_microdollars,
		             lease_id, lease_mark, settle_origins, terminal_at
		        FROM tr_gateway_authorization`,
	}).Do(func(row *spanner.Row) error {
		gotAuthCount++
		var id, outcome, leaseID string
		var settled bool
		var cost int64
		var mark spanner.NullString
		var origins []spanner.NullString
		var termAt spanner.NullTime
		if err := row.Columns(&id, &settled, &outcome, &cost, &leaseID, &mark, &origins, &termAt); err != nil {
			return err
		}
		want, ok := wantAuths[id]
		if !ok {
			return fmt.Errorf("unexpected tr_gateway_authorization %s", id)
		}
		var gotOrigins []string
		for _, o := range origins {
			if o.Valid {
				gotOrigins = append(gotOrigins, o.StringVal)
			}
		}
		if !settled || outcome != want.outcome || cost != want.cost || leaseID != exp.refMain.LeaseID ||
			mark != want.mark || !slices.Equal(gotOrigins, want.origins) || !termAt.Valid {
			return fmt.Errorf("tr_gateway_authorization %s = (settled=%v outcome=%s cost=%d mark=%v origins=%v term=%v)",
				id, settled, outcome, cost, mark, gotOrigins, termAt.Valid)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_gateway_authorization: %v", exp.label, err)
	}
	if gotAuthCount != len(wantAuths) {
		t.Fatalf("%s: tr_gateway_authorization count = %d, want %d", exp.label, gotAuthCount, len(wantAuths))
	}

	wantRes := map[string]spanner.NullString{
		exp.vecLive.ReservationID:  {StringVal: "Credits", Valid: true},
		exp.vecDrain.ReservationID: {StringVal: "Credits", Valid: true},
		exp.res3ID:                 {},
	}
	gotResCount := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT reservation_id, settled, actual_micro, settled_usage_type, terminal_at FROM tr_reservation",
	}).Do(func(row *spanner.Row) error {
		gotResCount++
		var id string
		var settled bool
		var actual spanner.NullInt64
		var usageType spanner.NullString
		var termAt spanner.NullTime
		if err := row.Columns(&id, &settled, &actual, &usageType, &termAt); err != nil {
			return err
		}
		wantType, ok := wantRes[id]
		if !ok || !settled || !actual.Valid || actual.Int64 != 0 || usageType != wantType || !termAt.Valid {
			return fmt.Errorf("tr_reservation %s = (settled=%v actual=%v type=%v term=%v)",
				id, settled, actual, usageType, termAt.Valid)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_reservation: %v", exp.label, err)
	}
	if gotResCount != len(wantRes) {
		t.Fatalf("%s: tr_reservation count = %d, want %d", exp.label, gotResCount, len(wantRes))
	}

	// Verify tr_generation rows with exact payloads.
	wantAuthCreated := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	wantGens := map[string]expectedVectorRows{
		exp.vecLive.Generation.ID:  exp.vecLive,
		exp.vecDrain.Generation.ID: exp.vecDrain,
	}
	gotGenCount := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT generation_id, workspace_id, key_hash, created_at, terminal_at, payload FROM tr_generation",
	}).Do(func(row *spanner.Row) error {
		gotGenCount++
		var id, ws, kh, payload string
		var createdAt, termAt time.Time
		if err := row.Columns(&id, &ws, &kh, &createdAt, &termAt, &payload); err != nil {
			return err
		}
		want, ok := wantGens[id]
		if !ok {
			return fmt.Errorf("unexpected tr_generation %s", id)
		}
		wantPayload := expectedSettledPayload(t, want.Generation.Payload, wantAuthCreated)
		if ws != want.Generation.WorkspaceID || kh != want.Generation.KeyHash ||
			!createdAt.UTC().Equal(wantAuthCreated) || termAt.IsZero() || payload != wantPayload {
			return fmt.Errorf("tr_generation %s mismatch: ws=%s kh=%s created=%v", id, ws, kh, createdAt)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_generation: %v", exp.label, err)
	}
	if gotGenCount != len(wantGens) {
		t.Fatalf("%s: tr_generation count = %d, want %d", exp.label, gotGenCount, len(wantGens))
	}

	// Verify tr_operational_analytics_outbox activity rows with exact payloads.
	wantAct := map[string]expectedVectorRows{
		exp.vecLive.Activity.EventID:  exp.vecLive,
		exp.vecDrain.Activity.EventID: exp.vecDrain,
	}
	gotActCount := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT shard, commit_ts, event_kind, event_id, payload FROM tr_operational_analytics_outbox",
	}).Do(func(row *spanner.Row) error {
		gotActCount++
		var shard int64
		var commitTS time.Time
		var kind, id, payload string
		if err := row.Columns(&shard, &commitTS, &kind, &id, &payload); err != nil {
			return err
		}
		want, ok := wantAct[id]
		if !ok || shard != want.Activity.Shard || kind != want.Activity.EventKind ||
			commitTS.IsZero() || payload != expectedSettledPayload(t, want.Activity.Payload, wantAuthCreated) {
			return fmt.Errorf("tr_operational_analytics_outbox %s mismatch: shard=%d kind=%q", id, shard, kind)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_operational_analytics_outbox: %v", exp.label, err)
	}
	if gotActCount != len(wantAct) {
		t.Fatalf("%s: tr_operational_analytics_outbox count = %d, want %d", exp.label, gotActCount, len(wantAct))
	}

	// Verify tr_analytics_outbox benchmark rows with exact payloads.
	wantBench := map[string]expectedVectorRows{
		exp.vecLive.Benchmark.EventID:  exp.vecLive,
		exp.vecDrain.Benchmark.EventID: exp.vecDrain,
	}
	gotBenchCount := 0
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: "SELECT shard, commit_ts, event_id, payload FROM tr_analytics_outbox",
	}).Do(func(row *spanner.Row) error {
		gotBenchCount++
		var shard int64
		var commitTS time.Time
		var id, payload string
		if err := row.Columns(&shard, &commitTS, &id, &payload); err != nil {
			return err
		}
		want, ok := wantBench[id]
		if !ok || shard != want.Benchmark.Shard || commitTS.IsZero() ||
			payload != expectedSettledPayload(t, want.Benchmark.Payload, wantAuthCreated) {
			return fmt.Errorf("tr_analytics_outbox %s mismatch: shard=%d", id, shard)
		}
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_analytics_outbox: %v", exp.label, err)
	}
	if gotBenchCount != len(wantBench) {
		t.Fatalf("%s: tr_analytics_outbox count = %d, want %d", exp.label, gotBenchCount, len(wantBench))
	}

	// Verify tr_settle_followup rows with exact window_start timestamps and totals.
	type followUpKey struct {
		ws, keyHash, window string
		start               time.Time
	}
	type followUpVal struct {
		gen       int64
		dueAt     spanner.NullTime
		pendingAt spanner.NullTime
		refill    spanner.NullInt64
		model     spanner.NullString
		provider  spanner.NullString
		calledAt  spanner.NullTime
		total     spanner.NullInt64
		alerted   bool
	}
	gotFollowUps := map[followUpKey]followUpVal{}
	if err := db.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT workspace_id, key_hash, spend_window, window_start, generation, due_at, pending_since,
		             refill_generation, model, provider, called_at, total, alerted
		        FROM tr_settle_followup`,
	}).Do(func(row *spanner.Row) error {
		var k followUpKey
		var v followUpVal
		if err := row.Columns(&k.ws, &k.keyHash, &k.window, &k.start, &v.gen, &v.dueAt, &v.pendingAt,
			&v.refill, &v.model, &v.provider, &v.calledAt, &v.total, &v.alerted); err != nil {
			return err
		}
		k.start = k.start.UTC()
		gotFollowUps[k] = v
		return nil
	}); err != nil {
		t.Fatalf("%s: read tr_settle_followup: %v", exp.label, err)
	}
	if len(gotFollowUps) != 4 {
		t.Fatalf("%s: tr_settle_followup count = %d, want 4: %+v", exp.label, len(gotFollowUps), gotFollowUps)
	}
	wsFollow, ok := gotFollowUps[followUpKey{ws: exp.wsMain, start: time.Unix(0, 0).UTC()}]
	if !ok || wsFollow.gen != 2 || !wsFollow.refill.Valid || wsFollow.refill.Int64 != 2 ||
		wsFollow.model.StringVal != "fixture-lab/model-v1" || wsFollow.provider.StringVal != "fixture-provider" ||
		!wsFollow.calledAt.Valid || !wsFollow.calledAt.Time.UTC().Equal(wantAuthCreated) ||
		wsFollow.total.Valid || wsFollow.alerted || !wsFollow.dueAt.Valid || !wsFollow.pendingAt.Valid {
		t.Fatalf("%s: workspace follow-up row mismatch: %+v", exp.label, wsFollow)
	}
	for _, wk := range []struct {
		window string
		start  time.Time
	}{
		{string(keywindow.Daily), wantDay},
		{string(keywindow.Weekly), wantWeek},
		{string(keywindow.Monthly), wantMonth},
	} {
		v, ok := gotFollowUps[followUpKey{ws: exp.wsMain, keyHash: exp.keyHash, window: wk.window, start: wk.start}]
		if !ok || v.gen != 2 || !v.total.Valid || v.total.Int64 != keyUsageTotal ||
			v.alerted || !v.dueAt.Valid || !v.pendingAt.Valid {
			t.Fatalf("%s: key follow-up (%s, %v) mismatch: found=%v val=%+v", exp.label, wk.window, wk.start, ok, v)
		}
	}

	return reapBody, reapDigest
}

// runStopForGap exercises Store.StopForGap through a real auditor member over
// the same abort interceptor so the gap-stop commit site is covered without
// polluting the clean-book lifecycle with an expected AlertGap.
func runStopForGap(t *testing.T, ic *abortFirstCommitInterceptor, cfgTemplate Config) {
	t.Helper()
	ctx := context.Background()
	dbName := storetest.UniqueID("abgap")[:20]
	adminDB, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(adminDB.Close)
	svcDB, err := emulator.Client(ctx, dbName, ic.dialOptions()...)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcDB.Close)

	const (
		ws      = "ws-gap-1"
		leaseID = "L-gap-1"
	)
	now := time.Now().UTC()
	if _, err := adminDB.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(10_000), "reserved": int64(1000), "trust_tier": int64(3),
		}),
		storetest.Member("gap-owner", 1),
		spanner.InsertMap("tr_lease", map[string]any{
			"workspace_id": ws, "lease_id": leaseID, "region": "us-central1",
			"workspace_shard": int64(0), "owner_node": "gap-owner", "owner_epoch": int64(1),
			"state": "open", "granted": int64(1000), "allocation": int64(1000),
			"expiry": now.Add(5 * time.Minute), "key_status_version": int64(1),
		}),
		spanner.InsertMap("tr_lease_donor", map[string]any{
			"workspace_id": ws, "lease_id": leaseID, "credit_shard": int64(0), "allocation": int64(1000),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	ps, _ := fakePubSub(t)
	var alertMu sync.Mutex
	var alerts []string
	member := cfgTemplate
	member.Admission, member.Auditor = false, true
	member.Address, member.Listener = storetest.UniqueID("gapaud"), nil
	fixedGapClock := func() time.Time { return now }
	member.auditorClock = fixedGapClock
	member.Pending.Clock = fixedGapClock
	member.Alert = func(subject, what string) {
		alertMu.Lock()
		alerts = append(alerts, what+": "+subject)
		alertMu.Unlock()
	}
	stopAud := start(t, member, Clients{Spanner: svcDB, PubSub: ps})

	logPub, err := settlelog.OpenLog(ps, faultSettleTopic, settlelog.Settings{Deadline: 2 * time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	defer logPub.Stop()
	// Publish sequence 2 without sequence 1 so the auditor detects a gap and calls StopForGap.
	data, err := record.Encode(record.Record{
		Version: record.Version, Lease: leaseID, Epoch: 1, Seq: 2, Kind: record.Checkpoint,
		Checkpoint: &record.CheckpointOf{KeyStatus: 1},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := logPub.Publish(leaseID, data, nil).Wait(ctx); err != nil {
		t.Fatalf("publish gap record: %v", err)
	}

	eventually(t, 2*time.Minute, "gap lease stopped at sequence 2", func() (bool, error) {
		row, err := adminDB.Single().ReadRow(ctx, "tr_lease",
			spanner.Key{ws, leaseID}, []string{"gap_seq", "state", "commit_version"})
		if err != nil {
			return false, err
		}
		var gap spanner.NullInt64
		var state string
		var ver int64
		if err := row.Columns(&gap, &state, &ver); err != nil {
			return false, err
		}
		if !gap.Valid {
			return false, nil
		}
		if gap.Int64 != 2 || state != "open" || ver != 0 {
			return false, fmt.Errorf("unexpected gap lease state: gap=%d state=%s ver=%d", gap.Int64, state, ver)
		}
		alertMu.Lock()
		defer alertMu.Unlock()
		return slices.Contains(alerts, auditor.AlertGap+": "+leaseID), nil
	})
	stopAud()
}

// runStopForAge exercises Store.StopForAge synchronously over the same abort
// interceptor without starting a service or waiting on a ticker.
func runStopForAge(t *testing.T, ic *abortFirstCommitInterceptor, storeCfg store.Config) {
	t.Helper()
	ctx := context.Background()
	dbName := storetest.UniqueID("abage")[:20]
	adminDB, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(adminDB.Close)
	svcDB, err := emulator.Client(ctx, dbName, ic.dialOptions()...)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcDB.Close)

	const (
		ws      = "ws-age-1"
		leaseID = "L-age-1"
	)
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	now := time.Now().UTC()
	if _, err := adminDB.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(10_000), "reserved": int64(1000), "trust_tier": int64(3),
		}),
		storetest.Member("age-owner", 1),
		spanner.InsertMap("tr_lease", map[string]any{
			"workspace_id": ws, "lease_id": leaseID, "region": "us-central1",
			"workspace_shard": int64(0), "owner_node": "age-owner", "owner_epoch": int64(1),
			"state": "open", "granted": int64(1000), "allocation": int64(1000),
			"expiry": now.Add(5 * time.Minute), "key_status_version": int64(1),
			"granted_at": now.Add(-26 * 24 * time.Hour),
		}),
		spanner.InsertMap("tr_lease_donor", map[string]any{
			"workspace_id": ws, "lease_id": leaseID, "credit_shard": int64(0), "allocation": int64(1000),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	svcStore, err := store.New(svcDB, storeCfg)
	if err != nil {
		t.Fatal(err)
	}
	callCtx, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()

	res, _, err := svcStore.Commit(callCtx, []store.CommitRequest{{
		Ref: ref, ReadVersion: 0, AppliedSeq: 1,
	}})
	if err != nil || len(res) != 1 || res[0].Refused != store.RefusedTooOld {
		t.Fatalf("aged lease Commit: res=%+v err=%v, want RefusedTooOld", res, err)
	}

	ok, ts, err := svcStore.StopForAge(callCtx, ref, 0)
	if err != nil || !ok || ts.IsZero() {
		t.Fatalf("StopForAge: ok=%v ts=%v err=%v", ok, ts, err)
	}

	row, err := adminDB.Single().ReadRow(ctx, "tr_lease",
		spanner.Key{ws, leaseID}, []string{"gap_seq", "state", "commit_version"})
	if err != nil {
		t.Fatal(err)
	}
	var gap spanner.NullInt64
	var state string
	var ver int64
	if err := row.Columns(&gap, &state, &ver); err != nil {
		t.Fatal(err)
	}
	if !gap.Valid || gap.Int64 != 1 || state != "open" || ver != 0 {
		t.Fatalf("unexpected aged lease state: gap=%v state=%s ver=%d", gap, state, ver)
	}
}

// TestAbortedCommitAtEachCommitSite verifies that every Spanner commit site in
// fastpath/ is accounted for, injects Aborted on the first mutating Commit at
// every request-lifecycle commit site (identified by calling function, not by
// transaction tag alone), confirms the retry of the exact same transaction and
// logical rows commits, and checks all accounting tables independently for both
// clean and fault runs as well as comparing them.
func TestAbortedCommitAtEachCommitSite(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	guard := time.AfterFunc(5*time.Minute, func() { panic(t.Name() + " did not finish within 5 minutes") })
	t.Cleanup(func() { guard.Stop() })

	// Every Spanner commit site in fastpath/ that runs during a request or its aftermath.
	requestCommitSites := map[string]bool{
		"internal/store:(*Store).Join":                      true,
		"internal/store:(*Store).Heartbeat":                 true,
		"internal/store:(*Store).Grant":                     true,
		"internal/store:(*Store).InsertLeasedAuthorization": true,
		"internal/store:(*Store).Renew":                     true,
		"internal/store:(*Store).ShortfallWrite":            true,
		"internal/store:(*Store).OwnerMarkDraining":         true,
		"internal/store:(*Store).Revoke":                    true,
		"internal/store:(*Store).AuditorMarkDraining":       true,
		"internal/store:(*Store).Append":                    true,
		"internal/store:(*Store).Reap":                      true,
		"internal/store:(*Store).Commit":                    true,
		"internal/store:(*Store).StopForGap":                true,
		"internal/store:(*Store).StopForAge":                true,
		"internal/store:(*Store).StageRecords":              true,
		"internal/store:(*Store).DropStaged":                true,
		"internal/store:(*Store).WriteRecords":              true,
		"internal/store:(*Store).writeSettles":              true,
		"internal/store:(*Store).CloseLease":                true,
		"internal/store:(*Store).markOpenPack":              true,
		"internal/store:(*Store).markClosedPack":            true,
		"internal/store:(*Store).RetireLease":               true,
	}

	// Operator and CLI commit sites that never run on the request path.
	operatorCommitSites := map[string]bool{
		"internal/store:(*Store).Leave":                  true,
		"internal/store:(*Store).SetWorkspace":           true,
		"internal/store:(*Store).DisableAll":             true,
		"internal/store:(*Store).Release":                true,
		"internal/store:(*Store).ReleaseAll":             true,
		"internal/store:(*Store).Pause":                  true,
		"internal/store:(*Store).Resume":                 true,
		"internal/store:(*Store).Arm":                    true,
		"internal/store:(*Store).HoldBackfill":           true,
		"internal/store:(*Store).ReleaseStamped":         true,
		"internal/store:(*Store).SetDecide":              true,
		"internal/store:(*Store).DecideOffAll":           true,
		"internal/store:(*Store).DecideRestore":          true,
		"internal/store:(*Store).DeleteDecide":           true,
		"internal/store:(*Store).applyBackfillCandidate": true,
		"internal/store:(*Store).applyCensusLease":       true,
	}

	// Fail immediately if a new Spanner commit site in fastpath/ is unlisted.
	checkCommitSiteInventory(t, requestCommitSites, operatorCommitSites)

	vecLive := loadGoldenVector(t, "older_wire_basic")
	vecDrain := loadGoldenVector(t, "async_v1_wire")
	expLive := decodeExpectedVectorRows(t, vecLive)
	expDrain := decodeExpectedVectorRows(t, vecDrain)
	estLive, admLive := admissionForVector(t, vecLive)
	estDrain, admDrain := admissionForVector(t, vecDrain)

	// Pin WriteSettles key window booking to one UTC instant so UTC midnight,
	// week, or month boundaries never split the two settles or the two runs.
	fixedBookAt := time.Date(2026, 10, 14, 15, 30, 0, 0, time.UTC)

	runLifecycle := func(t *testing.T, label string, injectAbort bool) (tableSnapshot, *abortFirstCommitInterceptor) {
		t.Helper()
		ctx := context.Background()
		dbName := storetest.UniqueID("abrt")[:20]
		adminDB, err := emulator.Database(ctx, dbName, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(adminDB.Close)

		ic := newAbortFirstCommitInterceptor(injectAbort)
		t.Cleanup(ic.releaseCommit)
		t.Cleanup(ic.releaseMarkPackDone)
		svcDB, err := emulator.Client(ctx, dbName, ic.dialOptions()...)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(svcDB.Close)

		a, b, c := listen(t), listen(t), listen(t)
		const (
			ws      = "ws-vec-1"
			keyHash = "key-vec-1"
		)
		// Order listeners so b owns ws-vec-1 among {a, b, c}.
		lns := []net.Listener{a, b, c}
		sort.Slice(lns, func(i, j int) bool {
			return ring.Score(lns[i].Addr().String(), ring.ShardKey(ws, 0)) <
				ring.Score(lns[j].Addr().String(), ring.ShardKey(ws, 0))
		})
		a, c, b = lns[0], lns[1], lns[2]

		// Pick a second workspace name owned by c among {a, b, c} for Revoke and AuditorMarkDraining.
		wsRevoke := ""
		for i := 0; ; i++ {
			cand := fmt.Sprintf("ws-rev-%d", i)
			sk := ring.ShardKey(cand, 0)
			if ring.Score(c.Addr().String(), sk) > ring.Score(a.Addr().String(), sk) &&
				ring.Score(c.Addr().String(), sk) > ring.Score(b.Addr().String(), sk) {
				wsRevoke = cand
				break
			}
		}

		// Seed workspaces, credit balances, and key counter on adminDB so setup
		// writes do not pass through the service interceptor.
		if _, err := adminDB.Apply(ctx, []*spanner.Mutation{
			storetest.Enabled(ws),
			storetest.Enabled(wsRevoke),
			spanner.InsertMap("tr_credit_balance", map[string]any{
				"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3),
			}),
			spanner.InsertMap("tr_credit_balance", map[string]any{
				"workspace_id": wsRevoke, "shard": int64(0), "total_credits": int64(10_000), "trust_tier": int64(3),
			}),
			spanner.InsertMap("tr_key_limit", map[string]any{
				"key_hash": keyHash, "shard": int64(0), "usage": int64(0), "byok_usage": int64(0),
				"reserved": int64(0), "include_byok": true, "day_usage": int64(0),
				"week_usage": int64(0), "month_usage": int64(0),
			}),
		}); err != nil {
			t.Fatal(err)
		}

		ps, _ := fakePubSub(t)
		var ownerAhead, auditorAhead, frontDoorAhead atomic.Int64
		ownerClock := func() time.Time { return time.Now().Add(time.Duration(ownerAhead.Load())) }
		auditorClock := func() time.Time { return time.Now().Add(time.Duration(auditorAhead.Load())) }
		frontDoorClock := func() time.Time { return time.Now().Add(time.Duration(frontDoorAhead.Load())) }

		// Lengthen every production timeout to minutes so real wall-clock latency
		// cannot flip answers; only injected clocks drive expiry, reap, revoke, and close.
		tune := func(cfg *Config) {
			cfg.SettleHedge = 2 * time.Minute
			cfg.Store.LiveFor = 10 * time.Minute
			cfg.Store.Window = 5 * time.Minute
			cfg.Store.Skew = 2 * time.Second
			cfg.Store.PublishDeadline = 2 * time.Minute
			cfg.Store.Grace = 5 * time.Minute
			cfg.Store.MaxLife = 10 * time.Minute
			cfg.Switch = 5 * time.Minute
			cfg.SwitchAttempt = 0
			cfg.Ring = 5 * time.Minute
			cfg.Owner.AnswerWait = 2 * time.Minute
			cfg.Owner.HeartbeatEvery = 2 * time.Minute
			cfg.Owner.FirstHeartbeat = 5 * time.Minute
			cfg.Owner.RenewEvery = 500 * time.Millisecond
			cfg.Owner.StreamReap = owner.StreamReap{AfterAdmission: 5 * time.Minute, AfterHeartbeat: 5 * time.Minute}
			// Size top-ups to 2500 with LowWater 0 so one lease holds all 5 main
			// requests and req5's live overrun triggers ShortfallWrite.
			cfg.Owner.TopUps.LowWater = 0
			cfg.Owner.TopUps.Min = 2500
			cfg.Owner.TopUps.Max = 2500
			cfg.FrontDoor.OwnerWait = 2 * time.Minute
			cfg.FrontDoor.PublishWait = 2 * time.Minute
			cfg.FrontDoor.PublishMax = 2 * time.Minute
			cfg.FrontDoor.PeerWait = 2 * time.Minute
			cfg.FrontDoor.AppendWithin = 2 * time.Minute
			cfg.FrontDoor.AnswerWithin = 10 * time.Minute
			cfg.FrontDoor.WithdrawWithin = 5 * time.Minute
			cfg.FrontDoor.ProbeEvery = 5 * time.Minute
			cfg.FrontDoor.RevokeAfter = 5 * time.Minute
			cfg.FrontDoor.RevokeEvery = 100 * time.Millisecond
			cfg.Runtime.CommitEvery = 100 * time.Millisecond
			cfg.Runtime.RetireEvery = 250 * time.Millisecond
			cfg.Runtime.Retry = 100 * time.Millisecond
			cfg.Runtime.Wait = 2 * time.Minute
			cfg.Runtime.ForgetAfter = 24 * time.Hour
			cfg.Runtime.DrainOverdue = 0
			cfg.Ticker.Every = 300 * time.Millisecond
			cfg.Ticker.Wait = 2 * time.Minute
			cfg.Pending.Every = 250 * time.Millisecond
			cfg.Pending.DropEvery = 250 * time.Millisecond
			cfg.Pending.Wait = 2 * time.Minute
			cfg.Pending.Overdue = 0
			cfg.Pending.Clock = auditorClock
			cfg.Stopping = 2 * time.Minute
			cfg.HandOff = 2 * time.Minute
			cfg.startDeadline = 2 * time.Minute
			cfg.startStall = 5 * time.Minute
			cfg.warmStall = 5 * time.Minute
			cfg.failStop = 2 * time.Minute
			cfg.ownerClock = ownerClock
			cfg.auditorClock = auditorClock
			cfg.frontDoorClock = frontDoorClock
			cfg.booksAt = func(time.Time) time.Time { return fixedBookAt }
		}

		// Start owner c with HandOff 0 before startFaultCluster so a's initial ring
		// read sees both b and c, and stopping c leaves its lease open for Revoke
		// and AuditorMarkDraining.
		cCfg := config(c)
		cCfg.Auditor = false
		tune(&cCfg)
		cCfg.HandOff = 0
		stopC := start(t, cCfg, Clients{Spanner: svcDB, PubSub: ps})

		adminStore, err := store.New(adminDB, cCfg.Store)
		if err != nil {
			t.Fatal(err)
		}
		eventually(t, 2*time.Minute, "owner c joined ring", func() (bool, error) {
			members, _, err := adminStore.Members(ctx)
			if err != nil {
				return false, err
			}
			for _, m := range members {
				if m.Address == c.Addr().String() && m.Live {
					return true, nil
				}
			}
			return false, nil
		})

		cluster := startFaultCluster(t, svcDB, ps, a, b,
			func(_ bool, cfg *Config) { tune(cfg) },
			func(cfg *Config) {
				tune(cfg)
				cfg.WriteSettles = true
			})
		cluster.gw.Client.Timeout = 2 * time.Minute

		svcStore, err := store.New(svcDB, cCfg.Store)
		if err != nil {
			t.Fatal(err)
		}
		svcStore.SetInsertDeadline(2 * time.Minute)

		admitOn := func(targetWS string, ownerLn net.Listener, req frontdoor.AuthorizeOf) (frontdoor.Authorized, frontdoor.Envelope) {
			t.Helper()
			req.Workspace = targetWS
			req.Boot = []byte("boot-vec-1")
			var got frontdoor.Authorized
			var env frontdoor.Envelope
			eventually(t, 2*time.Minute, "admission of "+req.Request, func() (bool, error) {
				var err error
				got, err = cluster.gw.Authorize(ctx, req)
				if err != nil || got.Status != frontdoor.Admitted {
					return false, nil
				}
				env, err = frontdoor.Open(key, got.Envelope)
				return err == nil && env.Owner == ownerLn.Addr().String(), err
			})
			return got, env
		}

		// Admit all five requests on ws-vec-1 under one lease of allocation 2500.
		got1, env1 := admitOn(ws, b, frontdoor.AuthorizeOf{Request: "req-live", Estimate: estLive, Admission: admLive})
		ref := store.LeaseRef{Workspace: ws, LeaseID: env1.Lease}

		got2, env2 := admitOn(ws, b, frontdoor.AuthorizeOf{Request: "req-drain", Estimate: estDrain, Admission: admDrain})
		if env2.Lease != ref.LeaseID {
			t.Fatalf("%s: req-drain lease %s, want %s", label, env2.Lease, ref.LeaseID)
		}
		got3, env3 := admitOn(ws, b, frontdoor.AuthorizeOf{Request: "req-refund", Estimate: 40})
		if env3.Lease != ref.LeaseID {
			t.Fatalf("%s: req-refund lease %s, want %s", label, env3.Lease, ref.LeaseID)
		}
		got4, env4 := admitOn(ws, b, frontdoor.AuthorizeOf{Request: "req-stream", Estimate: 200, Stream: true})
		if env4.Lease != ref.LeaseID {
			t.Fatalf("%s: req-stream lease %s, want %s", label, env4.Lease, ref.LeaseID)
		}
		got5, env5 := admitOn(ws, b, frontdoor.AuthorizeOf{Request: "req-shortfall", Estimate: 100})
		if env5.Lease != ref.LeaseID {
			t.Fatalf("%s: req-shortfall lease %s, want %s", label, env5.Lease, ref.LeaseID)
		}

		// Admit two requests on wsRevoke owned by c for Revoke and AuditorMarkDraining.
		gotRev1, envRev1 := admitOn(wsRevoke, c, frontdoor.AuthorizeOf{Request: "rev-1", Estimate: 40})
		refRevoke := store.LeaseRef{Workspace: wsRevoke, LeaseID: envRev1.Lease}
		gotRev2, envRev2 := admitOn(wsRevoke, c, frontdoor.AuthorizeOf{Request: "rev-2", Estimate: 40})
		if envRev2.Lease != refRevoke.LeaseID {
			t.Fatalf("%s: rev-2 lease %s, want %s", label, envRev2.Lease, refRevoke.LeaseID)
		}

		// Send a heartbeat on the open stream req4 and wait until it is stored in tr_lease_hold.
		streamHash := sha256.Sum256([]byte("req-stream/1"))
		streamBasis := []byte(`{"request":"req-stream","boot":"boot-vec-1"}`)
		hbAns, err := cluster.gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
			Envelope: got4.Envelope, GatewaySeq: 1, Hash: streamHash[:],
			Usage: 10, Running: 150, Basis: streamBasis,
		})
		if err != nil || hbAns.Status != frontdoor.Accepted {
			t.Fatalf("%s: heartbeat req-stream: %+v %v", label, hbAns, err)
		}
		eventually(t, 2*time.Minute, "stream heartbeat persisted in tr_lease_hold", func() (bool, error) {
			loaded, err := adminStore.Load(ctx, ref)
			if err != nil {
				return false, err
			}
			for _, h := range loaded.Holds {
				if h.AuthorizationID == env4.Auth && h.RunningCharge.Valid && h.RunningCharge.Int64 == 150 {
					return true, nil
				}
			}
			return false, nil
		})

		// Wait for one lease renewal so Store.Renew is exercised and retried. The
		// aborted one may be another node's, and a node that stops before it
		// retries never does.
		firstLease, _, err := adminStore.ReadLease(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		eventually(t, 2*time.Minute, "lease renewed once", func() (bool, error) {
			cur, _, err := adminStore.ReadLease(ctx, ref)
			return err == nil && cur.Expiry.After(firstLease.Expiry) && ic.abortRetried("internal/store:(*Store).Renew"), err
		})

		// Insert leased authorization and reservation rows through svcStore.
		auth1, res1, full1 := prepareMarkedVector(t, vecLive, ref.LeaseID, got1.Envelope, got1.EndOfLife)
		if out, code := svcStore.InsertLeasedAuthorization(ctx, auth1, res1); out != store.Inserted && out != store.Landed {
			t.Fatalf("%s: InsertLeasedAuthorization req 1: outcome=%s code=%s", label, out, code)
		}
		auth2, res2, full2 := prepareMarkedVector(t, vecDrain, ref.LeaseID, got2.Envelope, got2.EndOfLife)
		if out, code := svcStore.InsertLeasedAuthorization(ctx, auth2, res2); out != store.Inserted && out != store.Landed {
			t.Fatalf("%s: InsertLeasedAuthorization req 2: outcome=%s code=%s", label, out, code)
		}
		const (
			auth3ID = "gwa-fault-refund"
			res3ID  = "res-fault-refund-3"
		)
		created3 := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
		payload3, err := json.Marshal(map[string]any{
			"id": auth3ID, "workspace_id": ws, "key_hash": keyHash,
			"credit_reservation_id": res3ID, "estimated_microdollars": 40,
			"model_id": "fixture-lab/model-v1", "provider": "fixture-provider",
			"usage_type": "Credits", "settled": false,
			"fastpath_envelope": got3.Envelope, "fastpath_end_of_life": gwauth.EndOfLifeText(got3.EndOfLife),
			"created_at": "2026-10-14T12:00:00Z", "idempotency_key": "refund-asked-late",
			"idempotency_fingerprint": strings.Repeat("a", 64), "stage_d_boot_kid": "boot-vec-1",
		})
		if err != nil {
			t.Fatal(err)
		}
		auth3 := gwauth.AuthorizationRow{
			AuthorizationID: auth3ID, WorkspaceID: ws, KeyHash: keyHash, ReservationID: res3ID,
			ModelID: "fixture-lab/model-v1", Provider: "fixture-provider", UsageType: "Credits",
			EstimatedMicrodollars: 40, CreatedAt: created3, Payload: string(payload3),
			IdempotencyFingerprint: strings.Repeat("a", 64), StageDBootKid: "boot-vec-1",
			LeaseID: ref.LeaseID, LeaseMark: "",
		}
		res3 := gwauth.ReservationRow{
			ReservationID: res3ID, WorkspaceID: ws, KeyHash: keyHash, HoldUsageType: "Credits",
			AuthorizationID: auth3ID, IdempotencyScope: gwauth.ScopeOf(ws, keyHash, "refund-asked-late"),
			IdempotencyFingerprint: strings.Repeat("a", 64), ExpiresAt: created3.Add(2 * time.Hour),
		}
		if out, code := svcStore.InsertLeasedAuthorization(ctx, auth3, res3); out != store.Inserted && out != store.Landed {
			t.Fatalf("%s: InsertLeasedAuthorization req 3: outcome=%s code=%s", label, out, code)
		}

		// Settle req5 live for 300 while 2240 remains held on the 2500 lease so
		// ShortfallWrite raises shortfall_total by 40. Gate auditor Commit on ref
		// until ShortfallWrite commits so Commit cannot preempt it.
		full5 := []byte(`{"request":"req-shortfall","boot":"Ym9vdC12ZWMtMQ==","charge":300}`)
		ic.holdCommit(ref)
		ans5, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: got5.Envelope, Charge: 300, Full: full5, Money: []byte(`{"cost":300}`),
		})
		if err != nil || ans5.Status != frontdoor.Won || ans5.Charge != 300 {
			t.Fatalf("%s: settle req-shortfall: %+v %v", label, ans5, err)
		}
		eventually(t, 2*time.Minute, "shortfall written to tr_lease", func() (bool, error) {
			cur, _, err := adminStore.ReadLease(ctx, ref)
			return err == nil && cur.ShortfallTotal == 40, err
		})
		ic.releaseCommit()

		// Settle req1 live while the lease is open so WriteSettles, WriteRecords,
		// markOpenPack, and DropStaged all run while the stream req4 stays open.
		ans1, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: got1.Envelope, Charge: vecLive.Charge, Full: full1,
			Money: []byte(fmt.Sprintf(`{"cost":%d}`, vecLive.Charge)), Origin: vecLive.Origin,
		})
		if err != nil || ans1.Status != frontdoor.Won || ans1.Charge != vecLive.Charge {
			t.Fatalf("%s: settle req-live: %+v %v", label, ans1, err)
		}
		eventually(t, 2*time.Minute, "live settles written, packs marked open, and staged dropped", func() (bool, error) {
			row, err := adminDB.Single().ReadRow(ctx, "tr_gateway_authorization",
				spanner.Key{auth1.AuthorizationID}, []string{"settled"})
			if err != nil {
				return false, err
			}
			var settled bool
			if err := row.Column(0, &settled); err != nil || !settled {
				return false, err
			}
			packs, _, err := adminStore.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			done := 0
			for _, p := range packs {
				for _, w := range p.Winners {
					if (w.AuthorizationID == env1.Auth || w.AuthorizationID == env5.Auth) && p.WorkDoneAt.Valid {
						done++
					}
				}
			}
			if done < 2 {
				return false, nil
			}
			var staged int64
			err = adminDB.Single().Query(ctx, spanner.Statement{
				SQL: "SELECT COUNT(*) FROM tr_lease_staged",
			}).Do(func(row *spanner.Row) error { return row.Column(0, &staged) })
			return err == nil && staged == 0, err
		})

		// Stop c without handoff (calls Heartbeat leaving; refRevoke stays open),
		// send two refunds spanning RevokeAfter on frontDoorClock, and wait for Revoke.
		ic.stopping(c.Addr().String())
		stopC()
		refundMoney := []byte(`{"cost":0,"boot":"Ym9vdC12ZWMtMQ=="}`)
		revAns1, err := cluster.gw.Refund(ctx, frontdoor.RefundOf{Envelope: gotRev1.Envelope, Money: refundMoney})
		if err != nil || revAns1.Status != frontdoor.Recorded {
			t.Fatalf("%s: drain refund rev-1: %+v %v", label, revAns1, err)
		}
		frontDoorAhead.Add(int64(6 * time.Minute))
		revAns2, err := cluster.gw.Refund(ctx, frontdoor.RefundOf{Envelope: gotRev2.Envelope, Money: refundMoney})
		if err != nil || revAns2.Status != frontdoor.Recorded {
			t.Fatalf("%s: drain refund rev-2: %+v %v", label, revAns2, err)
		}
		eventually(t, 2*time.Minute, "refRevoke revoked by front door", func() (bool, error) {
			cur, _, err := adminStore.ReadLease(ctx, refRevoke)
			return err == nil && cur.Revoked && cur.State == "open", err
		})

		// Hold MarkPackDone's preliminary read on ref until CloseLease closes ref
		// so the drained pack deterministically takes the markClosedPack path.
		ic.holdMarkPackDone(ref)

		// Stop owner b so it hands off the open stream hold req4 and calls OwnerMarkDraining.
		ic.stopping(b.Addr().String())
		cluster.stops[b]()

		// Settle req2 and refund req3 through node a into the drain log.
		ans2, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: got2.Envelope, Charge: vecDrain.Charge, Full: full2,
			Money: []byte(fmt.Sprintf(`{"cost":%d}`, vecDrain.Charge)), Origin: vecDrain.Origin,
		})
		if err != nil || ans2.Status != frontdoor.Recorded {
			t.Fatalf("%s: drain settle req-drain: %+v %v", label, ans2, err)
		}
		ans3, err := cluster.gw.Refund(ctx, frontdoor.RefundOf{Envelope: got3.Envelope, Money: refundMoney})
		if err != nil || ans3.Status != frontdoor.Recorded {
			t.Fatalf("%s: drain refund req-refund: %+v %v", label, ans3, err)
		}

		// Advance auditorClock past expiry+Skew (AuditorMarkDraining on refRevoke),
		// past fence+Skew, past req4's deadline+Grace (Reap), and past expiry+MaxLife+Grace.
		auditorAhead.Add(int64(30 * time.Minute))

		eventually(t, 2*time.Minute, "drain rows and stream reap committed on both leases", func() (bool, error) {
			loaded, err := adminStore.Load(ctx, ref)
			if err != nil || len(loaded.Holds) != 0 {
				return false, err
			}
			packs, _, err := adminStore.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			winners := 0
			for _, p := range packs {
				winners += len(p.Winners)
			}
			if winners != 5 {
				return false, nil
			}
			rLease, _, err := adminStore.ReadLease(ctx, refRevoke)
			if err != nil || rLease.State == "open" {
				return false, err
			}
			rPacks, _, err := adminStore.LoadWinners(ctx, refRevoke)
			if err != nil {
				return false, err
			}
			rWinners := 0
			for _, p := range rPacks {
				rWinners += len(p.Winners)
			}
			return rWinners == 2, nil
		})

		// Advance auditorClock past Skew so closeAt closes both draining leases.
		auditorAhead.Add(int64(1 * time.Minute))

		eventually(t, 2*time.Minute, "both leases closed by auditor", func() (bool, error) {
			lMain, _, err := adminStore.ReadLease(ctx, ref)
			if err != nil || lMain.State != "closed" {
				return false, err
			}
			lRev, _, err := adminStore.ReadLease(ctx, refRevoke)
			return err == nil && lRev.State == "closed", err
		})

		// Release MarkPackDone on ref now that ref is closed so markClosedPack runs.
		ic.releaseMarkPackDone()

		eventually(t, 2*time.Minute, "drained marked settle written and all packs marked done", func() (bool, error) {
			leaseRow, err := adminDB.Single().ReadRow(ctx, "tr_lease",
				spanner.Key{ref.Workspace, ref.LeaseID}, []string{"retire_at"})
			if err != nil {
				return false, err
			}
			var retireAt spanner.NullTime
			if err := leaseRow.Column(0, &retireAt); err != nil {
				return false, err
			}
			if retireAt.Valid {
				return false, fmt.Errorf("lease retired before open row %s settled", auth3ID)
			}
			row, err := adminDB.Single().ReadRow(ctx, "tr_gateway_authorization",
				spanner.Key{auth2.AuthorizationID}, []string{"settled"})
			if err != nil {
				return false, err
			}
			var settled bool
			if err := row.Column(0, &settled); err != nil || !settled {
				return false, err
			}
			for _, r := range []store.LeaseRef{ref, refRevoke} {
				packs, _, err := adminStore.LoadWinners(ctx, r)
				if err != nil {
					return false, err
				}
				for _, p := range packs {
					if !p.WorkDoneAt.Valid {
						return false, nil
					}
				}
			}
			return true, nil
		})

		// Settle req3's unmarked rows as Python would, unblocking RetireLease's
		// mutating commit on the next retirement sweep.
		nowUTC := time.Now().UTC()
		if _, err := adminDB.Apply(ctx, []*spanner.Mutation{
			spanner.UpdateMap("tr_gateway_authorization", map[string]any{
				"authorization_id":            auth3ID,
				"settled":                     true,
				"finalization_outcome":        "refunded",
				"finalized_cost_microdollars": int64(0),
				"terminal_at":                 nowUTC,
			}),
			spanner.UpdateMap("tr_reservation", map[string]any{
				"reservation_id": res3ID,
				"settled":        true,
				"actual_micro":   int64(0),
				"terminal_at":    nowUTC,
			}),
		}); err != nil {
			t.Fatal(err)
		}

		eventually(t, 2*time.Minute, "both leases retired and staged records dropped", func() (bool, error) {
			for _, r := range []store.LeaseRef{ref, refRevoke} {
				leaseRow, err := adminDB.Single().ReadRow(ctx, "tr_lease",
					spanner.Key{r.Workspace, r.LeaseID}, []string{"retire_at"})
				if err != nil {
					return false, err
				}
				var retireAt spanner.NullTime
				if err := leaseRow.Column(0, &retireAt); err != nil || !retireAt.Valid {
					return false, err
				}
			}
			var staged int64
			err := adminDB.Single().Query(ctx, spanner.Statement{
				SQL: "SELECT COUNT(*) FROM tr_lease_staged",
			}).Do(func(row *spanner.Row) error { return row.Column(0, &staged) })
			return err == nil && staged == 0, err
		})

		// Stop remaining processes before checking books and snapshotting.
		ic.stopping(a.Addr().String())
		cluster.stops[a]()
		cluster.stopAuditor()

		if got := cluster.alerts(); len(got) != 0 {
			t.Fatalf("%s: expected zero auditor alerts, got %v", label, got)
		}

		reapBody, reapDigest := verifyAbortBooks(t, ctx, adminDB, adminStore, abortBooksExpectation{
			label: label, wsMain: ws, wsRevoke: wsRevoke, keyHash: keyHash,
			refMain: ref, refRevoke: refRevoke, bookAt: fixedBookAt,
			envLive: env1, envDrain: env2, envRefund: env3, envStream: env4, envShortfall: env5,
			envRev1: envRev1, envRev2: envRev2,
			fullLive: full1, fullDrain: full2, fullShort: full5,
			streamHash: streamHash, streamBasis: streamBasis,
			vecLive: expLive, vecDrain: expDrain, auth3ID: auth3ID, res3ID: res3ID,
		})

		// Cover StopForGap and StopForAge over the same interceptor in separate
		// databases so each expected AlertGap stays isolated from the clean-book
		// lifecycle.
		runStopForGap(t, ic, cCfg)
		runStopForAge(t, ic, cCfg.Store)

		d1 := sha256.Sum256(full1)
		d2 := sha256.Sum256(full2)
		d5 := sha256.Sum256(full5)
		digestLabels := map[string]string{
			hex.EncodeToString(d1[:]):         "<digest-1>",
			hex.EncodeToString(d2[:]):         "<digest-2>",
			hex.EncodeToString(d5[:]):         "<digest-5>",
			hex.EncodeToString(reapDigest[:]): "<digest-reap>",
		}
		replacements := [][2]string{
			{string(reapBody), "<reap-body>"},
			{got1.Envelope, "<env-1>"},
			{got2.Envelope, "<env-2>"},
			{got3.Envelope, "<env-3>"},
			{got4.Envelope, "<env-4>"},
			{got5.Envelope, "<env-5>"},
			{gotRev1.Envelope, "<env-rev-1>"},
			{gotRev2.Envelope, "<env-rev-2>"},
			{gwauth.EndOfLifeText(got1.EndOfLife), "<eol-1>"},
			{gwauth.EndOfLifeText(got2.EndOfLife), "<eol-2>"},
			{gwauth.EndOfLifeText(got3.EndOfLife), "<eol-3>"},
			{gwauth.EndOfLifeText(got4.EndOfLife), "<eol-4>"},
			{gwauth.EndOfLifeText(got5.EndOfLife), "<eol-5>"},
			{env1.Auth, "<auth-1>"},
			{env2.Auth, "<auth-2>"},
			{env3.Auth, "<auth-3>"},
			{env4.Auth, "<auth-4>"},
			{env5.Auth, "<auth-5>"},
			{envRev1.Auth, "<auth-rev-1>"},
			{envRev2.Auth, "<auth-rev-2>"},
			{ref.LeaseID, "<lease-main>"},
			{refRevoke.LeaseID, "<lease-revoke>"},
			{wsRevoke, "<ws-revoke>"},
			{a.Addr().String(), "<node-a>"},
			{b.Addr().String(), "<node-b>"},
			{c.Addr().String(), "<node-c>"},
			{cluster.auditorAddr, "<auditor>"},
		}
		return snapshotDatabase(t, ctx, adminDB, adminStore, []store.LeaseRef{ref, refRevoke}, replacements, digestLabels), ic
	}

	cleanSnap, cleanIC := runLifecycle(t, "clean", false)
	faultSnap, faultIC := runLifecycle(t, "fault", true)

	// Verify every request commit site ran, no unlisted or untagged site committed,
	// no unexpected rollback occurred, every legal markOpenPack rollback was
	// followed by markClosedPack committing that same pack, and in the fault run
	// every site had its first mutating commit aborted and retried for the same rows.
	for _, run := range []struct {
		label string
		ic    *abortFirstCommitInterceptor
		fault bool
	}{
		{"clean", cleanIC, false},
		{"fault", faultIC, true},
	} {
		ic := run.ic
		ic.mu.Lock()
		untagged := ic.untagged
		unexpected := slices.Clone(ic.unexpectedRollbacks)
		attributed, misattributed := ic.attributed, slices.Clone(ic.misattributed)
		legal := slices.Clone(ic.legalRollbacks)
		closedPacks := map[string]bool{}
		for k, v := range ic.closedPackCommitted {
			closedPacks[k] = v
		}
		committed := map[string]int{}
		for k, v := range ic.committed {
			committed[k] = v
		}
		mutating := map[string]int{}
		for k, v := range ic.mutatingCommitted {
			mutating[k] = v
		}
		aborted := map[string]abortedCommit{}
		for k, v := range ic.aborted {
			aborted[k] = *v
		}
		ic.mu.Unlock()

		if untagged != 0 {
			t.Fatalf("%s run saw %d untagged Spanner commits", run.label, untagged)
		}
		if len(unexpected) != 0 {
			t.Fatalf("%s run saw unexpected Spanner rollbacks: %v", run.label, unexpected)
		}
		// A canceled read is matched to its renewal by its goroutine alone.
		if attributed == 0 || len(misattributed) != 0 {
			t.Fatalf("%s run matched %d reads to their renewals, and wrongly: %v", run.label, attributed, misattributed)
		}
		for _, pack := range legal {
			if !closedPacks[pack] {
				t.Fatalf("%s run saw markOpenPack rollback for %s without a markClosedPack commit", run.label, pack)
			}
		}
		for site := range committed {
			if !requestCommitSites[site] {
				t.Fatalf("%s run committed unlisted site %s", run.label, site)
			}
		}
		for site := range aborted {
			if !requestCommitSites[site] {
				t.Fatalf("%s run aborted unlisted site %s", run.label, site)
			}
		}
		sites := make([]string, 0, len(requestCommitSites))
		for site := range requestCommitSites {
			sites = append(sites, site)
		}
		sort.Strings(sites)
		for _, site := range sites {
			if mutating[site] == 0 {
				t.Fatalf("%s run never executed a mutating commit at %s", run.label, site)
			}
			if run.fault {
				ab, ok := aborted[site]
				if !ok {
					t.Fatalf("fault run never aborted %s", site)
				}
				if !ab.retried {
					t.Errorf("fault run aborted %s (tx=%s op=%s) without matching retry; later commits: %v",
						site, ab.txID, ab.opKey, ab.later)
				}
			}
		}
	}

	// Compare normalized snapshots across every schema table between clean and fault runs.
	if !reflect.DeepEqual(faultSnap.winners, cleanSnap.winners) {
		t.Fatalf("tr_lease_winners mismatch:\nfault: %+v\nclean: %+v", faultSnap.winners, cleanSnap.winners)
	}
	if len(faultSnap.rows) != len(cleanSnap.rows) {
		t.Fatalf("table count mismatch: fault=%d clean=%d", len(faultSnap.rows), len(cleanSnap.rows))
	}
	var names []string
	for name := range cleanSnap.rows {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, tbl := range names {
		if !slices.Equal(faultSnap.rows[tbl], cleanSnap.rows[tbl]) {
			t.Fatalf("table %s differs between fault and clean runs:\nfault:\n%s\nclean:\n%s",
				tbl, strings.Join(faultSnap.rows[tbl], "\n"), strings.Join(cleanSnap.rows[tbl], "\n"))
		}
	}
}
