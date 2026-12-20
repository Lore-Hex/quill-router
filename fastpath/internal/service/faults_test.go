package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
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
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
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
	var bStoreCfg store.Config
	startNode := func(ln net.Listener) {
		cfg := config(ln)
		cfg.Auditor = false
		cfg.Alert = onAlert
		if setNode != nil {
			setNode(ln == b, &cfg)
		}
		if ln == b {
			bStoreCfg = cfg.Store
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	// Start owner b and wait for its ring row before starting a so a's first
	// ring read already sees b and never grants a stray lease for b's shard.
	startNode(b)
	ringReader, err := store.New(db, bStoreCfg)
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

// abortFirstCommitInterceptor answers the first Spanner Commit of each
// transaction tag with Aborted (and rolls back the emulator transaction without
// forwarding Commit) when injectAbort is true, and passes all later commits on.
// It also records every transaction tag committed, including untagged commits.
type abortFirstCommitInterceptor struct {
	injectAbort bool

	mu        sync.Mutex
	aborted   map[string]int
	committed map[string]int
	untagged  int
	rollbacks int
}

func newAbortFirstCommitInterceptor(injectAbort bool) *abortFirstCommitInterceptor {
	return &abortFirstCommitInterceptor{
		injectAbort: injectAbort,
		aborted:     map[string]int{},
		committed:   map[string]int{},
	}
}

func (a *abortFirstCommitInterceptor) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	if _, ok := req.(*sppb.RollbackRequest); ok {
		a.mu.Lock()
		a.rollbacks++
		a.mu.Unlock()
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	cr, ok := req.(*sppb.CommitRequest)
	if !ok {
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	txTag := cr.GetRequestOptions().GetTransactionTag()
	if txTag == "" {
		a.mu.Lock()
		a.untagged++
		a.mu.Unlock()
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	shouldAbort := false
	if a.injectAbort {
		a.mu.Lock()
		if a.aborted[txTag] == 0 {
			a.aborted[txTag] = 1
			shouldAbort = true
		}
		a.mu.Unlock()
	}
	if shouldAbort {
		// Release the Spanner emulator's single RW transaction lock without
		// committing so the client's immediate retry does not block.
		if len(cr.GetTransactionId()) > 0 {
			_ = invoker(ctx, "/google.spanner.v1.Spanner/Rollback", &sppb.RollbackRequest{
				Session:       cr.GetSession(),
				TransactionId: cr.GetTransactionId(),
			}, new(emptypb.Empty), cc)
		}
		st, err := status.New(codes.Aborted, "injected abort for "+txTag).WithDetails(&errdetails.RetryInfo{
			RetryDelay: durationpb.New(0),
		})
		if err != nil {
			return status.Error(codes.Aborted, "injected abort for "+txTag)
		}
		return st.Err()
	}
	err := invoker(ctx, method, req, reply, cc, opts...)
	if err == nil {
		if resp, ok := reply.(*sppb.CommitResponse); ok && resp.GetMultiplexedSessionRetry() == nil {
			a.mu.Lock()
			a.committed[txTag]++
			a.mu.Unlock()
		}
	}
	return err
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
	ref store.LeaseRef, replacements [][2]string, digestLabels map[string]string) tableSnapshot {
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
			"record_id": true,
		},
	}

	snap := tableSnapshot{rows: map[string][]string{}}
	for _, tbl := range tables {
		if tbl == "tr_lease_winners" {
			// Flatten winners across packs because commit batching and empty
			// tick packs vary in commit_version between runs.
			packs, _, err := s.LoadWinners(ctx, ref)
			if err != nil {
				t.Fatalf("load winners for snapshot: %v", err)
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
					// Keep NULL vs non-NULL so missing timestamps still fail.
					val = "<ts>"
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

// TestAbortedCommitAtEachCommitSite answers the first Spanner Commit of every
// store transaction tag on the request lifecycle with Aborted (without sending
// Commit on) and verifies that every listed commit site is reached, no unlisted
// commit site runs on this path, every retry commits, and every table's rows
// match a clean run without the fault.
func TestAbortedCommitAtEachCommitSite(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	endsWithinAMinute(t)

	// Every store commit site on the way of a request from node join and lease
	// grant to its rows, records, marked settle rows, pack end, drain, close,
	// and lease retirement.
	commitSites := []struct {
		tag  string
		site string
	}{
		{"fastpath-join", "store.Store.Join (membership.go)"},
		{"fastpath-heartbeat", "store.Store.Heartbeat (membership.go)"},
		{"fastpath-grant", "store.Store.Grant (grant.go)"},
		{store.LeasedEdgeTag, "store.Store.InsertLeasedAuthorization (gatewayauth.go)"},
		{"fastpath-renew", "store.Store.Renew (lease.go)"},
		{"fastpath-staging", "store.Store.StageRecords and DropStaged (records.go)"},
		{"fastpath-commit-v2", "store.Store.Commit (commit.go)"},
		{"fastpath-write-settles", "store.Store.WriteSettles (settlewrite.go)"},
		{"fastpath-write-records", "store.Store.WriteRecords (records.go)"},
		{"fastpath-mark-pack-done", "store.Store.MarkPackDone (close.go)"},
		{"fastpath-owner-mark-draining", "store.Store.OwnerMarkDraining (lease.go)"},
		{"fastpath-append", "store.Store.Append (drain.go)"},
		{"fastpath-close", "store.Store.CloseLease (close.go)"},
		{"fastpath-retire", "store.Store.RetireLease (retire.go)"},
	}
	listedTags := map[string]bool{}
	for _, site := range commitSites {
		listedTags[site.tag] = true
	}

	vecLive := loadGoldenVector(t, "older_wire_basic")
	vecDrain := loadGoldenVector(t, "async_v1_wire")
	estLive, admLive := admissionForVector(t, vecLive)
	estDrain, admDrain := admissionForVector(t, vecDrain)

	runLifecycle := func(t *testing.T, injectAbort bool) (tableSnapshot, *abortFirstCommitInterceptor) {
		t.Helper()
		ctx := context.Background()
		dbName := storetest.UniqueID("abrt")[:20]
		adminDB, err := emulator.Database(ctx, dbName, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(adminDB.Close)

		ic := newAbortFirstCommitInterceptor(injectAbort)
		svcDB, err := emulator.Client(ctx, dbName, option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(ic.unary)))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(svcDB.Close)

		const (
			ws      = "ws-vec-1"
			keyHash = "key-vec-1"
		)
		// Seed workspace, credit balance, and key counter on adminDB so test
		// setup writes do not go through the service interceptor.
		if _, err := adminDB.Apply(ctx, []*spanner.Mutation{
			storetest.Enabled(ws),
			spanner.InsertMap("tr_credit_balance", map[string]any{
				"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3),
			}),
			spanner.InsertMap("tr_key_limit", map[string]any{
				"key_hash": keyHash, "shard": int64(0), "usage": int64(0), "byok_usage": int64(0),
				"reserved": int64(0), "include_byok": true, "day_usage": int64(0),
				"week_usage": int64(0), "month_usage": int64(0),
			}),
		}); err != nil {
			t.Fatal(err)
		}

		a, b := listen(t), listen(t)
		// Order listeners so b owns ws-vec-1's shard by rendezvous hashing.
		if ring.Score(a.Addr().String(), ring.ShardKey(ws, 0)) > ring.Score(b.Addr().String(), ring.ShardKey(ws, 0)) {
			a, b = b, a
		}

		ps, _ := fakePubSub(t)
		var auditorAhead atomic.Int64
		auditorClock := func() time.Time { return time.Now().Add(time.Duration(auditorAhead.Load())) }
		tune := func(cfg *Config) {
			cfg.Ring = 200 * time.Millisecond
			cfg.Owner.RenewEvery = 200 * time.Millisecond
			cfg.HandOff = 10 * time.Second
			cfg.Runtime.CommitEvery = 200 * time.Millisecond
			cfg.Runtime.RetireEvery = 200 * time.Millisecond
			cfg.Ticker.Every = 200 * time.Millisecond
			cfg.Pending.Every = 200 * time.Millisecond
			cfg.Pending.DropEvery = 200 * time.Millisecond
			cfg.auditorClock = auditorClock
		}
		cluster := startFaultCluster(t, svcDB, ps, a, b,
			func(_ bool, cfg *Config) { tune(cfg) },
			func(cfg *Config) {
				tune(cfg)
				cfg.WriteSettles = true
			})

		adminStore, err := store.New(adminDB, config(a).Store)
		if err != nil {
			t.Fatal(err)
		}
		svcStore, err := store.New(svcDB, config(a).Store)
		if err != nil {
			t.Fatal(err)
		}

		// Wait until ring heartbeats commit for both nodes so fastpath-join
		// and fastpath-heartbeat are reached deterministically.
		eventually(t, 20*time.Second, "ring heartbeats committed", func() (bool, error) {
			members, _, err := adminStore.Members(ctx)
			if err != nil {
				return false, err
			}
			heartbeated := 0
			for _, m := range members {
				if (m.Address == a.Addr().String() || m.Address == b.Addr().String()) &&
					m.HeartbeatAt.After(m.StartedAt) {
					heartbeated++
				}
			}
			return heartbeated == 2, nil
		})

		admit := func(request string, estimate int64, admission string) (frontdoor.Authorized, frontdoor.Envelope) {
			t.Helper()
			var got frontdoor.Authorized
			var env frontdoor.Envelope
			eventually(t, 20*time.Second, "admission of "+request, func() (bool, error) {
				var err error
				got, err = cluster.gw.Authorize(ctx, frontdoor.AuthorizeOf{
					Workspace: ws, Request: request, Estimate: estimate,
					Boot: []byte("boot-vec-1"), Admission: admission,
				})
				if err != nil || got.Status != frontdoor.Admitted {
					return false, nil
				}
				env, err = frontdoor.Open(key, got.Envelope)
				return err == nil && env.Owner == b.Addr().String(), err
			})
			return got, env
		}

		// Request 1: marked settle on the live owner path.
		got1, env1 := admit("req-live", estLive, admLive)
		ref := store.LeaseRef{Workspace: ws, LeaseID: env1.Lease}

		// Wait for one lease renewal so fastpath-renew is reached.
		firstLease, _, err := adminStore.ReadLease(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		eventually(t, 20*time.Second, "lease renewed once", func() (bool, error) {
			cur, _, err := adminStore.ReadLease(ctx, ref)
			return err == nil && cur.Expiry.After(firstLease.Expiry), err
		})

		auth1, res1, full1 := prepareMarkedVector(t, vecLive, ref.LeaseID, got1.Envelope, got1.EndOfLife)
		if out, code := svcStore.InsertLeasedAuthorization(ctx, auth1, res1); out != store.Inserted && out != store.Landed {
			t.Fatalf("InsertLeasedAuthorization req 1: outcome=%s code=%s", out, code)
		}

		// Request 2: marked settle that will go through the drain log after b stops.
		got2, env2 := admit("req-drain", estDrain, admDrain)
		if env2.Lease != ref.LeaseID {
			t.Fatalf("req 2 lease %s, want %s", env2.Lease, ref.LeaseID)
		}
		auth2, res2, full2 := prepareMarkedVector(t, vecDrain, ref.LeaseID, got2.Envelope, got2.EndOfLife)
		if out, code := svcStore.InsertLeasedAuthorization(ctx, auth2, res2); out != store.Inserted && out != store.Landed {
			t.Fatalf("InsertLeasedAuthorization req 2: outcome=%s code=%s", out, code)
		}

		// Request 3: unmarked open authorization refunded later so CloseLease
		// and MarkPackDone leave retire_at NULL and RetireLease retires it.
		got3, env3 := admit("req-refund", 40, "")
		if env3.Lease != ref.LeaseID {
			t.Fatalf("req 3 lease %s, want %s", env3.Lease, ref.LeaseID)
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
			t.Fatalf("InsertLeasedAuthorization req 3: outcome=%s code=%s", out, code)
		}

		// Settle Request 1 live and wait for its marked rows and pack to finish
		// before stopping owner b so batch 1 and batch 2 stay deterministic.
		ans1, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: got1.Envelope, Charge: vecLive.Charge, Full: full1,
			Money: []byte(fmt.Sprintf(`{"cost":%d}`, vecLive.Charge)), Origin: vecLive.Origin,
		})
		if err != nil || ans1.Status != frontdoor.Won || ans1.Charge != vecLive.Charge {
			t.Fatalf("settle req 1: %+v %v", ans1, err)
		}
		eventually(t, 30*time.Second, "req 1 marked settle written and pack done", func() (bool, error) {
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
			for _, p := range packs {
				for _, w := range p.Winners {
					if w.AuthorizationID == env1.Auth {
						return p.WorkDoneAt.Valid, nil
					}
				}
			}
			return false, nil
		})

		// Stop owner b so it sets state leaving, hands off holds, and calls
		// OwnerMarkDraining.
		cluster.stops[b]()

		// Settle Request 2 and refund Request 3 through node a to the drain log.
		ans2, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: got2.Envelope, Charge: vecDrain.Charge, Full: full2,
			Money: []byte(fmt.Sprintf(`{"cost":%d}`, vecDrain.Charge)), Origin: vecDrain.Origin,
		})
		if err != nil || ans2.Status != frontdoor.Recorded {
			t.Fatalf("drain settle req 2: %+v %v", ans2, err)
		}
		ans3, err := cluster.gw.Refund(ctx, frontdoor.RefundOf{
			Envelope: got3.Envelope, Money: []byte(`{"cost":0}`),
		})
		if err != nil || ans3.Status != frontdoor.Recorded {
			t.Fatalf("drain refund req 3: %+v %v", ans3, err)
		}

		// Move the auditor clock past the lease fence so the ticker's next tick
		// sets the boundary, drains tr_lease_drain, and closes the lease.
		auditorAhead.Store(int64(time.Minute))

		eventually(t, 30*time.Second, "lease closed, req 2 written, and all packs done", func() (bool, error) {
			leaseRow, err := adminDB.Single().ReadRow(ctx, "tr_lease",
				spanner.Key{ref.Workspace, ref.LeaseID}, []string{"state", "retire_at"})
			if err != nil {
				return false, err
			}
			var state string
			var retireAt spanner.NullTime
			if err := leaseRow.Columns(&state, &retireAt); err != nil || state != "closed" {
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
			packs, _, err := adminStore.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			winners := 0
			for _, p := range packs {
				if !p.WorkDoneAt.Valid {
					return false, nil
				}
				winners += len(p.Winners)
			}
			return winners == 3, nil
		})

		// Settle Request 3's unmarked rows as Python would, unblocking
		// RetireLease on the auditor's retirement sweep.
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

		eventually(t, 30*time.Second, "lease retired and staged records dropped", func() (bool, error) {
			leaseRow, err := adminDB.Single().ReadRow(ctx, "tr_lease",
				spanner.Key{ref.Workspace, ref.LeaseID}, []string{"retire_at"})
			if err != nil {
				return false, err
			}
			var retireAt spanner.NullTime
			if err := leaseRow.Column(0, &retireAt); err != nil || !retireAt.Valid {
				return false, err
			}
			var staged int64
			err = adminDB.Single().Query(ctx, spanner.Statement{
				SQL: "SELECT COUNT(*) FROM tr_lease_staged",
			}).Do(func(row *spanner.Row) error { return row.Column(0, &staged) })
			return err == nil && staged == 0, err
		})

		// Stop remaining processes before snapshotting so background heartbeats
		// do not race the read.
		cluster.stops[a]()
		cluster.stopAuditor()

		if got := cluster.alerts(); len(got) != 0 {
			t.Fatalf("injectAbort=%v: expected zero auditor alerts, got %v", injectAbort, got)
		}

		d1 := sha256.Sum256(full1)
		d2 := sha256.Sum256(full2)
		digestLabels := map[string]string{
			hex.EncodeToString(d1[:]): "<digest-1>",
			hex.EncodeToString(d2[:]): "<digest-2>",
		}
		replacements := [][2]string{
			{got1.Envelope, "<env-1>"},
			{got2.Envelope, "<env-2>"},
			{got3.Envelope, "<env-3>"},
			{gwauth.EndOfLifeText(got1.EndOfLife), "<eol-1>"},
			{gwauth.EndOfLifeText(got2.EndOfLife), "<eol-2>"},
			{gwauth.EndOfLifeText(got3.EndOfLife), "<eol-3>"},
			{env1.Auth, "<auth-1>"},
			{env2.Auth, "<auth-2>"},
			{env3.Auth, "<auth-3>"},
			{ref.LeaseID, "<lease>"},
			{a.Addr().String(), "<node-a>"},
			{b.Addr().String(), "<node-b>"},
			{cluster.auditorAddr, "<auditor>"},
		}
		return snapshotDatabase(t, ctx, adminDB, adminStore, ref, replacements, digestLabels), ic
	}

	cleanSnap, cleanIC := runLifecycle(t, false)
	faultSnap, faultIC := runLifecycle(t, true)

	// Fail if any untagged commit occurred, if any listed tag was not aborted
	// and retried to commit, or if any unlisted tag committed on this path.
	for label, ic := range map[string]*abortFirstCommitInterceptor{"clean": cleanIC, "fault": faultIC} {
		ic.mu.Lock()
		untagged := ic.untagged
		rollbacks := ic.rollbacks
		committed := map[string]int{}
		for k, v := range ic.committed {
			committed[k] = v
		}
		aborted := map[string]int{}
		for k, v := range ic.aborted {
			aborted[k] = v
		}
		ic.mu.Unlock()

		if untagged != 0 {
			t.Fatalf("%s run saw %d untagged Spanner commits", label, untagged)
		}
		if rollbacks != 0 {
			t.Fatalf("%s run saw %d rolled-back Spanner transactions (a retry failed instead of committing)", label, rollbacks)
		}
		for tag := range committed {
			if !listedTags[tag] {
				t.Fatalf("%s run committed tag %q which is missing from the commit-site table", label, tag)
			}
		}
		for tag := range aborted {
			if !listedTags[tag] {
				t.Fatalf("%s run aborted tag %q which is missing from the commit-site table", label, tag)
			}
		}
		for _, site := range commitSites {
			if committed[site.tag] == 0 {
				t.Fatalf("%s run never committed %s (%s)", label, site.tag, site.site)
			}
			if label == "fault" && aborted[site.tag] != 1 {
				t.Fatalf("fault run aborted %s (%s) %d times, want 1", site.tag, site.site, aborted[site.tag])
			}
		}
	}

	// Verify nothing was quarantined and compare every table between clean and
	// fault runs.
	if len(cleanSnap.rows["tr_lease_quarantine"]) != 0 || len(faultSnap.rows["tr_lease_quarantine"]) != 0 {
		t.Fatalf("quarantine not empty: clean=%v fault=%v",
			cleanSnap.rows["tr_lease_quarantine"], faultSnap.rows["tr_lease_quarantine"])
	}
	if !reflect.DeepEqual(faultSnap.winners, cleanSnap.winners) {
		t.Fatalf("tr_lease_winners mismatch:\nfault: %+v\nclean: %+v", faultSnap.winners, cleanSnap.winners)
	}
	if len(faultSnap.winners) != 3 {
		t.Fatalf("winner count = %d, want 3: %+v", len(faultSnap.winners), faultSnap.winners)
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
	if len(faultSnap.rows["tr_lease"]) != 1 {
		t.Fatalf("tr_lease count = %d, want 1", len(faultSnap.rows["tr_lease"]))
	}
	if len(faultSnap.rows["tr_generation"]) != 2 {
		t.Fatalf("tr_generation count = %d, want 2 (both marked settles written by auditor)", len(faultSnap.rows["tr_generation"]))
	}
	if len(faultSnap.rows["tr_settle_followup"]) != 4 {
		t.Fatalf("tr_settle_followup count = %d, want 4 (workspace + daily/weekly/monthly)", len(faultSnap.rows["tr_settle_followup"]))
	}
	if len(faultSnap.rows["tr_credit_balance"]) != 1 ||
		!strings.Contains(faultSnap.rows["tr_credit_balance"][0], "total_usage=400") ||
		!strings.Contains(faultSnap.rows["tr_credit_balance"][0], "reserved=0") {
		t.Fatalf("tr_credit_balance = %v, want total_usage=400 and reserved=0", faultSnap.rows["tr_credit_balance"])
	}
	if len(faultSnap.rows["tr_key_limit"]) != 1 ||
		!strings.Contains(faultSnap.rows["tr_key_limit"][0], "usage=400") {
		t.Fatalf("tr_key_limit = %v, want usage=400", faultSnap.rows["tr_key_limit"])
	}
}
