package service

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/pubsub/v2/pstest"
	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

const serveHangGuard = 5 * time.Minute

type serveAlert struct {
	Subject string `json:"subject"`
	What    string `json:"what"`
}

type serveCommand struct {
	Cmd       string  `json:"cmd"`
	Node      string  `json:"node,omitempty"`
	Workspace string  `json:"workspace,omitempty"`
	Seconds   float64 `json:"seconds,omitempty"`
	Lease     string  `json:"lease,omitempty"`
	After     string  `json:"after,omitempty"`
}

type serveWinner struct {
	AuthorizationID string `json:"authorization_id"`
	Kind            string `json:"kind"`
	Charge          int64  `json:"charge"`
	FromDrain       bool   `json:"from_drain"`
	WorkDone        bool   `json:"work_done"`
}

type serveLease struct {
	LeaseID        string        `json:"lease_id"`
	OwnerNode      string        `json:"owner_node"`
	State          string        `json:"state"`
	Granted        int64         `json:"granted"`
	Allocation     int64         `json:"allocation"`
	Consumed       int64         `json:"consumed"`
	ShortfallTotal int64         `json:"shortfall_total"`
	DoorRaised     int64         `json:"door_raised"`
	Returned       int64         `json:"returned"`
	FaultUsage     int64         `json:"fault_usage"`
	Revoked        bool          `json:"revoked"`
	HoldsListedSeq *int64        `json:"holds_listed_seq"`
	DrainedBy      *string       `json:"drained_by"`
	Retired        bool          `json:"retired"`
	OpenHolds      int           `json:"open_holds"`
	PendingPacks   int           `json:"pending_packs"`
	Winners        []serveWinner `json:"winners"`
}

type serveSums struct {
	Credits    int64 `json:"credits"`
	Usage      int64 `json:"usage"`
	Reserved   int64 `json:"reserved"`
	Consumed   int64 `json:"consumed"`
	FaultUsage int64 `json:"fault_usage"`
}

type serveStatus struct {
	Enabled         bool  `json:"enabled"`
	Open            int64 `json:"open"`
	Revoked         int64 `json:"revoked"`
	Draining        int64 `json:"draining"`
	Closed          int64 `json:"closed"`
	ClosedUnretired int64 `json:"closed_unretired"`
	LeaseReserved   int64 `json:"lease_reserved"`
	CreditReserved  int64 `json:"credit_reserved"`
	PendingPacks    int64 `json:"pending_packs"`
	Staged          int64 `json:"staged"`
}

type serveRun struct {
	cancel context.CancelFunc
	done   chan struct{}
	err    error
}

func startRun(cfg Config, clients Clients) *serveRun {
	ctx, cancel := context.WithCancel(context.Background())
	r := &serveRun{cancel: cancel, done: make(chan struct{})}
	go func() {
		r.err = Run(ctx, cfg, clients)
		close(r.done)
	}()
	return r
}

type heldListener struct {
	base   net.Listener
	mu     sync.Mutex
	active *sessionListener
	closed bool
	done   chan struct{}
}

type sessionListener struct {
	held   *heldListener
	conns  chan net.Conn
	closed chan struct{}
	once   sync.Once
}

func newHeldListener(base net.Listener) *heldListener {
	h := &heldListener{base: base, done: make(chan struct{})}
	go h.acceptLoop()
	return h
}

func resetConn(conn net.Conn) {
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetLinger(0)
	}
	_ = conn.Close()
}

func (h *heldListener) acceptLoop() {
	defer close(h.done)
	for {
		conn, err := h.base.Accept()
		if err != nil {
			return
		}
		h.mu.Lock()
		s := h.active
		h.mu.Unlock()
		if s == nil {
			resetConn(conn)
			continue
		}
		select {
		case s.conns <- conn:
		case <-s.closed:
			resetConn(conn)
		}
	}
}

func (h *heldListener) acquire() net.Listener {
	s := &sessionListener{
		held:   h,
		conns:  make(chan net.Conn),
		closed: make(chan struct{}),
	}
	h.mu.Lock()
	if h.closed {
		h.mu.Unlock()
		close(s.closed)
		return s
	}
	h.active = s
	h.mu.Unlock()
	return s
}

func (h *heldListener) close() error {
	h.mu.Lock()
	h.closed = true
	s := h.active
	h.active = nil
	h.mu.Unlock()
	if s != nil {
		_ = s.Close()
	}
	err := h.base.Close()
	<-h.done
	return err
}

func (s *sessionListener) Accept() (net.Conn, error) {
	select {
	case <-s.closed:
		return nil, net.ErrClosed
	default:
	}
	select {
	case conn := <-s.conns:
		return conn, nil
	case <-s.closed:
		return nil, net.ErrClosed
	}
}

func (s *sessionListener) Close() error {
	s.once.Do(func() {
		s.held.mu.Lock()
		if s.held.active == s {
			s.held.active = nil
		}
		s.held.mu.Unlock()
		close(s.closed)
	})
	return nil
}

func (s *sessionListener) Addr() net.Addr {
	return s.held.base.Addr()
}

type observedMembership struct {
	ring.Membership
	beforeMembers func()
	afterMembers  func([]store.Member)
}

func (m observedMembership) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	if m.beforeMembers != nil {
		m.beforeMembers()
	}
	got, at, err := m.Membership.Members(ctx)
	if err == nil && m.afterMembers != nil {
		m.afterMembers(got)
	}
	return got, at, err
}

type serveNode struct {
	address     string
	held        *heldListener
	mu          sync.Mutex
	running     bool
	ln          net.Listener
	run         *serveRun
	epoch       int64
	memberCalls int
	initial     map[string]int64
	pending     map[string]int64
	installed   map[string]int64
}

func servingLiveEpochs(members []store.Member) map[string]int64 {
	seen := make(map[string]int64, len(members))
	for _, m := range members {
		if m.State == store.Serving && m.Live {
			seen[m.Address] = m.Epoch
		}
	}
	return seen
}

func (n *serveNode) beforeMembers() {
	// ring.Watcher calls Members sequentially in one goroutine, installing the
	// returned view before the next tick calls Members again. Promoting the
	// previous result here guarantees it has already been installed.
	n.mu.Lock()
	if n.pending != nil {
		n.installed = n.pending
		n.pending = nil
	}
	n.mu.Unlock()
}

func (n *serveNode) afterMembers(members []store.Member) {
	view := servingLiveEpochs(members)
	n.mu.Lock()
	n.memberCalls++
	if n.memberCalls == 1 {
		n.initial = view
	}
	n.pending = view
	n.mu.Unlock()
}

func (n *serveNode) markInitialInstalled() {
	// ring.Watch completes and installs its first read before the HTTP server
	// starts answering /owner/ping.
	n.mu.Lock()
	if n.installed == nil && n.initial != nil {
		n.installed = n.initial
	}
	n.mu.Unlock()
}

func (n *serveNode) installedSees(want map[string]int64) bool {
	n.mu.Lock()
	defer n.mu.Unlock()
	for addr, minEpoch := range want {
		if n.installed[addr] < minEpoch {
			return false
		}
	}
	return true
}

func waitInstalledViews(nodes ...*serveNode) error {
	want := make(map[string]int64, len(nodes))
	running := make([]*serveNode, 0, len(nodes))
	for _, n := range nodes {
		n.mu.Lock()
		if n.running {
			want[n.address] = n.epoch
			running = append(running, n)
		}
		n.mu.Unlock()
	}
	if len(running) == 0 {
		return nil
	}
	deadline := time.Now().Add(serveHangGuard)
	for {
		ready := true
		for _, n := range running {
			n.mu.Lock()
			run := n.run
			n.mu.Unlock()
			if run != nil {
				select {
				case <-run.done:
					return fmt.Errorf("node %s exited while waiting for ring views: %v", n.address, run.err)
				default:
				}
			}
			if !n.installedSees(want) {
				ready = false
			}
		}
		if ready {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("admission nodes did not install ring views for %v within %v", want, serveHangGuard)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

func serveConfig(ln net.Listener) Config {
	cfg := config(ln)
	// Keep production lives from Defaults() (MaxLife 2h20m, StreamReap 2h / 300s)
	// and raise Grace to 2m so PublishDeadline (1m) fits store.New's rule
	// PublishDeadline < Grace - 2*Skew. HeartbeatEvery is 5m so a slow machine
	// never fails a stream's second heartbeat with deadline_passed.
	cfg.Store.Grace = 2 * time.Minute
	cfg.Store.PublishDeadline = time.Minute
	cfg.Owner.HeartbeatEvery = 5 * time.Minute
	cfg.Owner.FirstHeartbeat = 5 * time.Minute
	// Spanner sets tr_lease.expiry from CURRENT_TIMESTAMP() + Window, while the
	// owner checks withinCutoff against ownerClock. Window must outlast a clock
	// advance past MaxLife + Grace so a live owner stays within cutoff when
	// reaping abandoned holds, and so a slow renewal never expires a live lease.
	cfg.Store.Window = 24 * time.Hour
	cfg.Store.LiveFor = time.Hour
	cfg.Owner.TopUps.IdleAfter = 24 * time.Hour
	cfg.Owner.TopUps.MaxLife = 24 * time.Hour
	// Store.Skew stays at Defaults()'s 2s; auditor.Runtime.closeAt stamps
	// endSince when a draining lease empties and requires a subsequent tick at
	// least Skew later. Tests advance the injected clock past Skew once open
	// holds reach zero so closing needs no elapsed wall time.
	cfg.SettleHedge = 0
	cfg.SwitchAttempt = 0
	// Retirement checks closed_at, which Spanner stamps at wall time, against
	// RetireClock; keeping RetireClock at wall time avoids false retire-overdue
	// alerts when auditorClock is moved forward.
	cfg.Runtime.RetireClock = time.Now

	// Every limit that only bounds a wait is at least one minute so slow
	// scheduling or emulator contention never turns a live call into a timeout.
	cfg.Owner.AnswerWait = 2 * time.Minute
	cfg.FrontDoor.OwnerWait = time.Minute
	cfg.FrontDoor.PublishWait = time.Minute
	cfg.FrontDoor.PublishMax = time.Minute
	cfg.FrontDoor.PeerWait = time.Minute
	cfg.FrontDoor.AppendWithin = time.Minute
	cfg.FrontDoor.AnswerWithin = 5 * time.Minute
	cfg.FrontDoor.WithdrawWithin = 5 * time.Minute
	cfg.FrontDoor.RevokeAfter = time.Hour
	cfg.Runtime.Wait = time.Minute
	cfg.Runtime.DrainOverdue = time.Hour
	cfg.Ticker.Wait = time.Minute
	cfg.Pending.Wait = time.Minute
	cfg.HandOff = 2 * time.Minute
	cfg.Stopping = 2 * time.Minute
	cfg.startDeadline = 2 * time.Minute
	cfg.startStall = serveHangGuard
	cfg.failStop = 2 * time.Minute

	// Keep polling loops responsive while giving emulator reads headroom under
	// CPU load and moderating background RW heartbeats and renewals.
	cfg.Switch = 3 * time.Second
	cfg.Ring = 3 * time.Second
	cfg.Owner.RenewEvery = 2 * time.Second
	cfg.Runtime.CommitEvery = 250 * time.Millisecond
	cfg.Ticker.Every = 250 * time.Millisecond
	cfg.Pending.Every = 250 * time.Millisecond
	cfg.Runtime.RetireEvery = time.Second
	return cfg
}

func (n *serveNode) start(
	ctx context.Context,
	s ring.Membership,
	clients Clients,
	envelopeKey []byte,
	ownerClock func() time.Time,
	onAlert func(subject, what string),
) error {
	n.mu.Lock()
	if n.running {
		n.mu.Unlock()
		return fmt.Errorf("node %s is already running", n.address)
	}
	prevEpoch := n.epoch
	n.memberCalls = 0
	n.initial = nil
	n.pending = nil
	n.installed = nil
	held := n.held
	n.mu.Unlock()

	ln := held.acquire()
	cfg := serveConfig(ln)
	cfg.Auditor = false
	cfg.Key = envelopeKey
	cfg.ownerClock = ownerClock
	cfg.ringStore = observedMembership{
		Membership:    s,
		beforeMembers: n.beforeMembers,
		afterMembers:  n.afterMembers,
	}
	cfg.Alert = onAlert

	run := startRun(cfg, clients)

	httpClient := &http.Client{Timeout: time.Minute}
	deadline := time.Now().Add(serveHangGuard)
	var epoch int64
	var startErr error
	for {
		select {
		case <-run.done:
			startErr = fmt.Errorf("node %s exited before serving: %v", n.address, run.err)
		default:
		}
		if startErr != nil {
			break
		}
		members, _, err := s.Members(ctx)
		if err == nil {
			for _, m := range members {
				if m.Address == n.address && m.State == store.Serving && m.Live && m.Epoch > prevEpoch {
					resp, pingErr := httpClient.Get("http://" + n.address + "/owner/ping")
					if pingErr == nil {
						_ = resp.Body.Close()
						if resp.StatusCode == http.StatusNoContent {
							epoch = m.Epoch
							break
						}
					}
				}
			}
		}
		if epoch > prevEpoch {
			break
		}
		if time.Now().After(deadline) {
			startErr = fmt.Errorf("node %s did not serve within %v", n.address, serveHangGuard)
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if startErr != nil {
		run.cancel()
		select {
		case <-run.done:
		case <-time.After(serveHangGuard):
			_ = ln.Close()
		}
		return startErr
	}

	n.markInitialInstalled()
	n.mu.Lock()
	n.running = true
	n.ln = ln
	n.run = run
	n.epoch = epoch
	n.mu.Unlock()
	return nil
}

func (n *serveNode) stop(kill bool) error {
	n.mu.Lock()
	if !n.running {
		n.mu.Unlock()
		return nil
	}
	ln, run := n.ln, n.run
	n.running = false
	n.ln = nil
	n.run = nil
	n.mu.Unlock()

	// Closing the session listener triggers p.fail in Run, bypassing p.leave
	// and o.Handoff as a kill does, while keeping the underlying port bound.
	if kill {
		_ = ln.Close()
	} else {
		run.cancel()
	}
	select {
	case <-run.done:
		run.cancel()
		if kill && errors.Is(run.err, net.ErrClosed) {
			return nil
		}
		return run.err
	case <-time.After(serveHangGuard):
		run.cancel()
		return fmt.Errorf("node %s did not stop within %v", n.address, serveHangGuard)
	}
}

type serveAuditor struct {
	member  Config
	clients Clients
	mu      sync.Mutex
	running bool
	run     *serveRun
	epoch   int64
}

func (a *serveAuditor) launch() (int64, *serveRun, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.running {
		return 0, nil, fmt.Errorf("auditor %s is already running", a.member.Address)
	}
	run := startRun(a.member, a.clients)
	a.running = true
	a.run = run
	return a.epoch, run, nil
}

func (a *serveAuditor) waitServing(ctx context.Context, s ring.Membership, prevEpoch int64, run *serveRun) error {
	deadline := time.Now().Add(serveHangGuard)
	var epoch int64
	var startErr error
	for {
		select {
		case <-run.done:
			startErr = fmt.Errorf("auditor %s exited before serving: %v", a.member.Address, run.err)
		default:
		}
		if startErr != nil {
			break
		}
		members, _, err := s.Members(ctx)
		if err == nil {
			for _, m := range members {
				if m.Address == a.member.Address && m.State == store.Serving && m.Live && m.Epoch > prevEpoch {
					epoch = m.Epoch
					break
				}
			}
		}
		if epoch > prevEpoch {
			break
		}
		if time.Now().After(deadline) {
			startErr = fmt.Errorf("member %s did not serve within %v", a.member.Address, serveHangGuard)
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if startErr != nil {
		run.cancel()
		select {
		case <-run.done:
		case <-time.After(serveHangGuard):
		}
		a.mu.Lock()
		if a.run == run {
			a.running = false
			a.run = nil
		}
		a.mu.Unlock()
		return startErr
	}
	a.mu.Lock()
	a.epoch = epoch
	a.mu.Unlock()
	return nil
}

func (a *serveAuditor) start(ctx context.Context, s ring.Membership) error {
	prevEpoch, run, err := a.launch()
	if err != nil {
		return err
	}
	return a.waitServing(ctx, s, prevEpoch, run)
}

func (a *serveAuditor) stop() error {
	a.mu.Lock()
	if !a.running {
		a.mu.Unlock()
		return nil
	}
	run := a.run
	a.running = false
	a.run = nil
	a.mu.Unlock()

	run.cancel()
	select {
	case <-run.done:
		return run.err
	case <-time.After(serveHangGuard):
		return fmt.Errorf("auditor %s did not stop within %v", a.member.Address, serveHangGuard)
	}
}

func readWorkspaceBooks(ctx context.Context, db *spanner.Client, s *store.Store, workspace string) (map[string]any, error) {
	var ids []string
	retired := map[string]bool{}
	err := db.Single().Query(ctx, spanner.Statement{
		SQL:    "SELECT lease_id, retire_at IS NOT NULL FROM tr_lease WHERE workspace_id = @w ORDER BY lease_id",
		Params: map[string]any{"w": workspace},
	}).Do(func(row *spanner.Row) error {
		var id string
		var isRetired bool
		if err := row.Columns(&id, &isRetired); err != nil {
			return err
		}
		ids = append(ids, id)
		retired[id] = isRetired
		return nil
	})
	if err != nil {
		return nil, err
	}

	leases := make([]serveLease, 0, len(ids))
	for _, id := range ids {
		ref := store.LeaseRef{Workspace: workspace, LeaseID: id}
		loaded, err := s.Load(ctx, ref)
		if err != nil {
			return nil, err
		}
		packs := loaded.Packs
		if loaded.Lease.State == "open" {
			packs, _, err = s.LoadWinners(ctx, ref)
			if err != nil {
				return nil, err
			}
		}
		pending := 0
		winners := []serveWinner{}
		for _, p := range packs {
			if !p.WorkDoneAt.Valid {
				pending++
			}
			for _, w := range p.Winners {
				winners = append(winners, serveWinner{
					AuthorizationID: w.AuthorizationID,
					Kind:            w.Kind,
					Charge:          w.Charge,
					FromDrain:       w.FromDrain,
					WorkDone:        p.WorkDoneAt.Valid,
				})
			}
		}
		l := loaded.Lease
		entry := serveLease{
			LeaseID:        id,
			OwnerNode:      l.Owner.Node,
			State:          l.State,
			Granted:        l.Granted,
			Allocation:     l.Allocation,
			Consumed:       l.Consumed,
			ShortfallTotal: l.ShortfallTotal,
			DoorRaised:     l.DoorRaised,
			Returned:       l.Returned,
			FaultUsage:     l.FaultUsage,
			Revoked:        l.Revoked,
			Retired:        retired[id],
			OpenHolds:      len(loaded.Holds),
			PendingPacks:   pending,
			Winners:        winners,
		}
		if l.HoldsListedSeq.Valid {
			v := l.HoldsListedSeq.Int64
			entry.HoldsListedSeq = &v
		}
		if l.DrainedBy.Valid {
			v := l.DrainedBy.StringVal
			entry.DrainedBy = &v
		}
		leases = append(leases, entry)
	}

	status, err := s.WorkspaceStatus(ctx, workspace)
	if err != nil {
		return nil, err
	}
	booked, err := s.Booked(ctx, workspace)
	if err != nil {
		return nil, err
	}
	sums, err := s.AuditSums(ctx, workspace)
	if err != nil {
		return nil, err
	}
	identityProblems, err := s.CheckIdentity(ctx, workspace)
	if err != nil {
		return nil, err
	}
	winnerProblems, err := s.CheckWinners(ctx, workspace)
	if err != nil {
		return nil, err
	}
	bookedUsageProblems, err := s.CheckBookedUsage(ctx, workspace)
	if err != nil {
		return nil, err
	}
	if identityProblems == nil {
		identityProblems = []string{}
	}
	if winnerProblems == nil {
		winnerProblems = []string{}
	}
	if bookedUsageProblems == nil {
		bookedUsageProblems = []string{}
	}

	return map[string]any{
		"ok":     true,
		"leases": leases,
		"booked": booked,
		"sums": serveSums{
			Credits:    sums.Credits,
			Usage:      sums.Usage,
			Reserved:   sums.Reserved,
			Consumed:   sums.Consumed,
			FaultUsage: sums.FaultUsage,
		},
		"status": serveStatus{
			Enabled:         status.Enabled,
			Open:            status.Open,
			Revoked:         status.Revoked,
			Draining:        status.Draining,
			Closed:          status.Closed,
			ClosedUnretired: status.ClosedUnretired,
			LeaseReserved:   status.LeaseReserved,
			CreditReserved:  status.CreditReserved,
			PendingPacks:    status.PendingPacks,
			Staged:          status.Staged,
		},
		"identity_problems":     identityProblems,
		"winner_problems":       winnerProblems,
		"booked_usage_problems": bookedUsageProblems,
	}, nil
}

// TestServeForPython runs two real admission nodes and one auditor member over
// a Spanner emulator database owned by another process, reading one JSON
// command per line from stdin and answering with one JSON line on stdout.
func TestServeForPython(t *testing.T) {
	dbPath := strings.TrimSpace(os.Getenv("FASTPATH_SERVE_DATABASE"))
	if dbPath == "" {
		t.Skip("set FASTPATH_SERVE_DATABASE to serve nodes for Python")
	}
	host := strings.TrimSpace(os.Getenv("SPANNER_EMULATOR_HOST"))
	addr, _, err := net.SplitHostPort(host)
	if err != nil || (addr != "localhost" && addr != "127.0.0.1" && addr != "::1") {
		t.Fatalf("SPANNER_EMULATOR_HOST %q must be a loopback host:port", host)
	}
	envelopeKey := key
	if rawKey := strings.TrimSpace(os.Getenv("FASTPATH_SERVE_KEY")); rawKey != "" {
		decoded, err := base64.StdEncoding.DecodeString(rawKey)
		if err != nil || len(decoded) < frontdoor.MinKeySize {
			t.Fatalf("FASTPATH_SERVE_KEY must be base64 of at least %d bytes", frontdoor.MinKeySize)
		}
		envelopeKey = decoded
	}

	ctx := context.Background()
	db, err := spanner.NewClientWithConfig(
		ctx,
		dbPath,
		spanner.ClientConfig{DisableNativeMetrics: true},
		option.WithEndpoint(host),
		option.WithoutAuthentication(),
		option.WithGRPCDialOption(grpc.WithTransportCredentials(insecure.NewCredentials())),
	)
	if err != nil {
		t.Fatalf("connect to %s: %v", dbPath, err)
	}
	t.Cleanup(db.Close)

	ps, psServer := fakePubSub(t)
	clients := Clients{Spanner: db, PubSub: ps}

	var alertMu sync.Mutex
	alerts := []serveAlert{}
	onAlert := func(subject, what string) {
		alertMu.Lock()
		alerts = append(alerts, serveAlert{Subject: subject, What: what})
		alertMu.Unlock()
	}

	var ahead atomic.Int64
	clock := func() time.Time { return time.Now().Add(time.Duration(ahead.Load())) }

	baseA, baseB := listen(t), listen(t)
	heldA, heldB := newHeldListener(baseA), newHeldListener(baseB)
	t.Cleanup(func() {
		_ = heldA.close()
		_ = heldB.close()
	})

	storeCfg := serveConfig(baseA).Store
	s, err := store.New(db, storeCfg)
	if err != nil {
		t.Fatal(err)
	}

	nodeA := &serveNode{address: baseA.Addr().String(), held: heldA}
	nodeB := &serveNode{address: baseB.Addr().String(), held: heldB}
	nodes := map[string]*serveNode{
		nodeA.address: nodeA,
		nodeB.address: nodeB,
	}
	memberAddr := storetest.UniqueID("auditor")

	member := serveConfig(baseA)
	member.Admission = false
	member.Auditor = true
	member.Address = memberAddr
	member.Listener = nil
	member.Key = envelopeKey
	member.WriteSettles = true
	member.Ring = 5 * time.Minute
	member.auditorClock = clock
	member.Alert = onAlert
	auditorNode := &serveAuditor{member: member, clients: clients}
	auditorPrevEpoch, auditorRun, err := auditorNode.launch()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := auditorNode.stop(); err != nil {
			t.Errorf("stopping auditor %s: %v", member.Address, err)
		}
	})

	// Registered after auditor and listener cleanups so LIFO order stops
	// admission nodes first, then the auditor, then closes the held listeners.
	t.Cleanup(func() {
		for _, n := range []*serveNode{nodeA, nodeB} {
			if err := n.stop(false); err != nil {
				t.Errorf("stopping %s: %v", n.address, err)
			}
		}
	})

	if err := nodeA.start(ctx, s, clients, envelopeKey, clock, onAlert); err != nil {
		t.Fatal(err)
	}
	if err := nodeB.start(ctx, s, clients, envelopeKey, clock, onAlert); err != nil {
		t.Fatal(err)
	}

	// Wait until both admission nodes' ring watchers have installed views
	// containing both serving front doors so neither grants a split-view lease.
	if err := waitInstalledViews(nodeA, nodeB); err != nil {
		t.Fatal(err)
	}

	if err := auditorNode.waitServing(ctx, s, auditorPrevEpoch, auditorRun); err != nil {
		t.Fatal(err)
	}

	writeJSON := func(v any) {
		data, err := json.Marshal(v)
		if err != nil {
			t.Fatalf("marshal response: %v", err)
		}
		if _, err := fmt.Fprintln(os.Stdout, string(data)); err != nil {
			t.Fatalf("write response: %v", err)
		}
	}

	writeJSON(map[string]any{
		"nodes": []string{nodeA.address, nodeB.address},
	})

	scanner := bufio.NewScanner(os.Stdin)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req serveCommand
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("decode command: %v", err)})
			continue
		}
		switch req.Cmd {
		case "stop":
			n, ok := nodes[req.Node]
			if !ok {
				writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown node %q", req.Node)})
				continue
			}
			if err := n.stop(false); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true})
		case "kill":
			n, ok := nodes[req.Node]
			if !ok {
				writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown node %q", req.Node)})
				continue
			}
			if err := n.stop(true); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true})
		case "start":
			n, ok := nodes[req.Node]
			if !ok {
				writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown node %q", req.Node)})
				continue
			}
			if err := n.start(ctx, s, clients, envelopeKey, clock, onAlert); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			if err := waitInstalledViews(nodeA, nodeB); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true, "node": n.address})
		case "stop_auditor":
			if err := auditorNode.stop(); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true})
		case "start_auditor":
			if err := auditorNode.start(ctx, s); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true})
		case "advance":
			if math.IsNaN(req.Seconds) || math.IsInf(req.Seconds, 0) || req.Seconds < 0 {
				writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("invalid advance seconds %v", req.Seconds)})
				continue
			}
			ahead.Add(int64(time.Duration(req.Seconds * float64(time.Second))))
			writeJSON(map[string]any{"ok": true})
		case "alerts":
			alertMu.Lock()
			copied := make([]serveAlert, len(alerts))
			copy(copied, alerts)
			alertMu.Unlock()
			writeJSON(map[string]any{"ok": true, "alerts": copied})
		case "leases":
			if req.Workspace == "" {
				writeJSON(map[string]any{"ok": false, "error": "workspace is required"})
				continue
			}
			resp, err := readWorkspaceBooks(ctx, db, s, req.Workspace)
			if err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(resp)
		case "clock":
			writeJSON(map[string]any{
				"ok":  true,
				"now": clock().UTC().Truncate(time.Microsecond).Format(time.RFC3339Nano),
			})
		case "wait_tick":
			if req.Lease == "" || req.After == "" {
				writeJSON(map[string]any{"ok": false, "error": "lease and after are required"})
				continue
			}
			after, err := time.Parse(time.RFC3339Nano, req.After)
			if err != nil {
				writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("parse after: %v", err)})
				continue
			}
			tickAt, closed, err := waitAckedTick(ctx, db, psServer, auditorRun, req.Lease, after.UTC())
			if err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			resp := map[string]any{"ok": true, "closed": closed}
			if !tickAt.IsZero() {
				resp["tick_at"] = tickAt.UTC().Format(time.RFC3339Nano)
			}
			writeJSON(resp)
		default:
			writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown command %q", req.Cmd)})
		}
	}
	if err := scanner.Err(); err != nil {
		t.Fatalf("read stdin: %v", err)
	}
}

type emptyMembership struct{}

func (emptyMembership) Join(context.Context, string, []string) (int64, time.Time, error) {
	return 0, time.Time{}, errors.New("unused")
}

func (emptyMembership) Heartbeat(context.Context, string, int64, string) (bool, time.Time, error) {
	return false, time.Time{}, errors.New("unused")
}

func (emptyMembership) Members(context.Context) ([]store.Member, time.Time, error) {
	return nil, time.Time{}, nil
}

func TestServeStartFailureReturnsWithoutWaiting(t *testing.T) {
	base := listen(t)
	held := newHeldListener(base)
	t.Cleanup(func() { _ = held.close() })

	node := &serveNode{address: base.Addr().String(), held: held}
	done := make(chan error, 1)
	go func() {
		// Passing a short key makes Run fail validation immediately.
		done <- node.start(context.Background(), emptyMembership{}, Clients{}, []byte("short"), time.Now, nil)
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("expected start to fail on invalid configuration")
		}
		if !strings.Contains(err.Error(), "exited before serving") {
			t.Fatalf("unexpected error: %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("start blocked after Run exited during startup")
	}
}

func TestServeObservedMembershipInstallsBeforeBarrier(t *testing.T) {
	node := &serveNode{address: "127.0.0.1:10001"}
	first := []store.Member{
		{Address: "127.0.0.1:10001", State: store.Serving, Live: true, Epoch: 1},
	}
	both := []store.Member{
		{Address: "127.0.0.1:10001", State: store.Serving, Live: true, Epoch: 1},
		{Address: "127.0.0.1:10002", State: store.Serving, Live: true, Epoch: 2},
	}
	wantBoth := map[string]int64{"127.0.0.1:10001": 1, "127.0.0.1:10002": 2}

	node.beforeMembers()
	node.afterMembers(first)
	// Before /owner/ping or a second tick, nothing is marked installed.
	if node.installedSees(map[string]int64{"127.0.0.1:10001": 1}) {
		t.Fatal("view reported installed before ring.Watch completed")
	}
	node.markInitialInstalled()
	if !node.installedSees(map[string]int64{"127.0.0.1:10001": 1}) {
		t.Fatal("initial view not installed after markInitialInstalled")
	}

	// Second read sees both nodes, but ring.Watcher may not have installed it yet.
	node.beforeMembers()
	node.afterMembers(both)
	if node.installedSees(wantBoth) {
		t.Fatal("second view reported installed before next watcher cycle")
	}
	// Calling markInitialInstalled again must not prematurely promote the second read.
	node.markInitialInstalled()
	if node.installedSees(wantBoth) {
		t.Fatal("markInitialInstalled prematurely promoted a later read")
	}

	// Entering the next Members call proves the previous read finished installing.
	node.beforeMembers()
	if !node.installedSees(wantBoth) {
		t.Fatal("second view not installed after next watcher cycle began")
	}
}

func TestServeHeldListenerKeepsPortAcrossKillAndRestart(t *testing.T) {
	base := listen(t)
	addr := base.Addr().String()
	held := newHeldListener(base)
	t.Cleanup(func() { _ = held.close() })

	first := held.acquire()
	if err := first.Close(); err != nil {
		t.Fatalf("close first session listener: %v", err)
	}

	// While the node is killed, no competing listener can claim its port.
	if competing, err := net.Listen("tcp", addr); err == nil {
		_ = competing.Close()
		t.Fatalf("competing listener bound released address %s", addr)
	}

	// Requests while killed fail right away instead of stalling on the backlog.
	client := &http.Client{Timeout: 10 * time.Second}
	if resp, err := client.Get("http://" + addr + "/owner/ping"); err == nil {
		_ = resp.Body.Close()
		t.Fatal("expected request to killed heldListener to fail")
	}

	// Restarting on a new session serves HTTP on the same address.
	second := held.acquire()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /owner/ping", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	srv := &http.Server{Handler: mux}
	served := make(chan error, 1)
	go func() { served <- srv.Serve(second) }()
	t.Cleanup(func() {
		_ = srv.Close()
		<-served
	})

	resp, err := client.Get("http://" + addr + "/owner/ping")
	if err != nil {
		t.Fatalf("GET after restart failed: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent {
		t.Fatalf("got status %d, want 204", resp.StatusCode)
	}
}

func waitAckedTick(
	ctx context.Context,
	db *spanner.Client,
	srv *pstest.Server,
	auditorRun *serveRun,
	leaseID string,
	after time.Time,
) (time.Time, bool, error) {
	deadline := time.Now().Add(serveHangGuard)
	for {
		select {
		case <-auditorRun.done:
			return time.Time{}, false, fmt.Errorf("auditor exited while waiting for tick on %s: %v", leaseID, auditorRun.err)
		default:
		}
		var latest time.Time
		for _, msg := range srv.Messages() {
			if msg.OrderingKey != leaseID || msg.Acks == 0 {
				continue
			}
			r, err := record.Decode(msg.Data)
			if err != nil || r.Kind != record.Tick || r.Lease != leaseID {
				continue
			}
			if !r.TickAt.Before(after) && r.TickAt.After(latest) {
				latest = r.TickAt
			}
		}
		if !latest.IsZero() {
			return latest, false, nil
		}
		var state string
		err := db.Single().Query(ctx, spanner.Statement{
			SQL:    "SELECT state FROM tr_lease@{FORCE_INDEX=tr_lease_by_id} WHERE lease_id = @l",
			Params: map[string]any{"l": leaseID},
		}).Do(func(row *spanner.Row) error {
			return row.Column(0, &state)
		})
		if err == nil && state == "closed" {
			return time.Time{}, true, nil
		}
		if time.Now().After(deadline) {
			return time.Time{}, false, fmt.Errorf("auditor did not ack a tick on %s at or after %s within %v",
				leaseID, after.UTC().Format(time.RFC3339Nano), serveHangGuard)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

type observedTickStore struct {
	auditor.TickStore
	mu     sync.Mutex
	lastAt time.Time
	rounds chan time.Time
}

func (o *observedTickStore) ScanExpired(ctx context.Context, region string, now time.Time, limit int) ([]store.Expired, time.Time, error) {
	o.mu.Lock()
	o.lastAt = now
	o.mu.Unlock()
	return o.TickStore.ScanExpired(ctx, region, now, limit)
}

func (o *observedTickStore) ScanDraining(ctx context.Context, region string, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	refs, err := o.TickStore.ScanDraining(ctx, region, after, limit)
	if err == nil && len(refs) < limit {
		o.mu.Lock()
		at := o.lastAt
		o.mu.Unlock()
		select {
		case o.rounds <- at:
		default:
			select {
			case <-o.rounds:
			default:
			}
			select {
			case o.rounds <- at:
			default:
			}
		}
	}
	return refs, err
}

// TestServeDefaultWindowExpiry checks the production 30-second lease expiry
// requirement directly against Defaults().Store and a real auditor ticker driven
// by an injected clock.
func TestServeDefaultWindowExpiry(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	def := Defaults()
	if def.Store.Window <= 0 || def.Store.Window > 30*time.Second {
		t.Fatalf("Defaults().Store.Window = %v, want positive and at most 30s", def.Store.Window)
	}

	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("defexp"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)

	ws := storetest.UniqueID("ws")
	ownerAddr := "127.0.0.1:19001"
	if _, err := db.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(ownerAddr, 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id":  ws,
			"shard":         int64(0),
			"total_credits": int64(100_000),
			"trust_tier":    int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	s, err := store.New(db, def.Store)
	if err != nil {
		t.Fatal(err)
	}
	leaseID := store.NewLeaseID()
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	grant, err := s.Grant(ctx, store.GrantRequest{
		Workspace:        ws,
		LeaseID:          leaseID,
		Region:           "us-central1",
		WorkspaceShard:   0,
		Owner:            store.Owner{Node: ownerAddr, Epoch: 1},
		Amount:           10_000,
		KeyStatusVersion: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	if grant.Refused != "" {
		t.Fatalf("grant refused: %v", grant.Refused)
	}
	if got := grant.Expiry.Sub(grant.CommitTS); got <= 0 || got > 30*time.Second {
		t.Fatalf("granted lease expiry window = %v, want positive and at most 30s", got)
	}

	ps, _ := fakePubSub(t)
	settle, err := settlelog.OpenLog(ps, "projects/spike/topics/settle-log", def.settle())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(settle.Stop)

	var clockUnixNano atomic.Int64
	beforeExpiry := grant.CommitTS.Add(29 * time.Second)
	clockUnixNano.Store(beforeExpiry.UnixNano())

	obs := &observedTickStore{
		TickStore: s,
		rounds:    make(chan time.Time, 1),
	}
	ticker, err := auditor.NewTicker(auditor.TickerConfig{
		Store:  obs,
		Log:    auditor.FromLog(settle),
		Region: "us-central1",
		Every:  50 * time.Millisecond,
		Limit:  100,
		Wait:   time.Minute,
		Clock:  func() time.Time { return time.Unix(0, clockUnixNano.Load()).UTC() },
	})
	if err != nil {
		t.Fatal(err)
	}
	tickerCtx, cancelTicker := context.WithCancel(ctx)
	tickerDone := make(chan error, 1)
	go func() { tickerDone <- ticker.Run(tickerCtx) }()
	t.Cleanup(func() {
		cancelTicker()
		select {
		case err := <-tickerDone:
			if err != nil && !errors.Is(err, context.Canceled) {
				t.Errorf("ticker exited with error: %v", err)
			}
		case <-time.After(serveHangGuard):
			t.Error("ticker did not stop")
		}
	})

	waitRoundAt := func(want time.Time) {
		t.Helper()
		guard := time.NewTimer(serveHangGuard)
		defer guard.Stop()
		for {
			select {
			case seen := <-obs.rounds:
				if !seen.Before(want) {
					return
				}
			case err := <-tickerDone:
				t.Fatalf("ticker exited early while waiting for round at %s: %v", want, err)
			case <-guard.C:
				t.Fatalf("ticker did not finish a round at or after %s within %v", want, serveHangGuard)
			}
		}
	}

	waitRoundAt(beforeExpiry)
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if lease.State != "open" {
		t.Fatalf("lease state before 30s expiry = %q, want open", lease.State)
	}

	atExpiry := grant.CommitTS.Add(30*time.Second + def.Store.Skew)
	clockUnixNano.Store(atExpiry.UnixNano())
	waitRoundAt(atExpiry)
	lease, _, err = s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if lease.State != "draining" {
		t.Fatalf("lease state at 30s + skew = %q, want draining", lease.State)
	}
	if !lease.DrainedBy.Valid || lease.DrainedBy.StringVal != "auditor" {
		t.Fatalf("lease drained_by = %+v, want auditor", lease.DrainedBy)
	}
	wantFence := grant.Expiry.Add(def.Store.Skew + def.Store.PublishDeadline)
	if !lease.FenceTime.Valid || !lease.FenceTime.Time.Equal(wantFence) {
		t.Fatalf("lease fence_time = %+v, want %s", lease.FenceTime, wantFence)
	}
}
