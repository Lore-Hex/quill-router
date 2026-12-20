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

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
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

type observedMembership struct {
	ring.Membership
	onMembers func([]store.Member)
}

func (m observedMembership) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	got, at, err := m.Membership.Members(ctx)
	if err == nil && m.onMembers != nil {
		m.onMembers(got)
	}
	return got, at, err
}

type serveNode struct {
	address string
	mu      sync.Mutex
	running bool
	ln      net.Listener
	cancel  context.CancelFunc
	done    chan error
	epoch   int64
	seen    map[string]bool
}

func (n *serveNode) recordMembers(members []store.Member) {
	seen := make(map[string]bool, len(members))
	for _, m := range members {
		if m.State == store.Serving && m.Live {
			seen[m.Address] = true
		}
	}
	n.mu.Lock()
	n.seen = seen
	n.mu.Unlock()
}

func (n *serveNode) seesAll(addresses ...string) bool {
	n.mu.Lock()
	defer n.mu.Unlock()
	for _, addr := range addresses {
		if !n.seen[addr] {
			return false
		}
	}
	return true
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
	// Store.Skew stays at Defaults()'s 2s because auditor.Runtime.closeAt stamps
	// endSince when a draining lease empties and then waits Skew before CloseLease.
	// A short Skew can only add up to 2s to close; on a slow machine ticks simply
	// arrive after Skew and still close the lease.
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
	ln net.Listener,
	s *store.Store,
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
	n.seen = nil
	n.mu.Unlock()

	if ln == nil {
		var err error
		ln, err = net.Listen("tcp", n.address)
		if err != nil {
			return fmt.Errorf("listen %s: %w", n.address, err)
		}
	}
	cfg := serveConfig(ln)
	cfg.Auditor = false
	cfg.Key = envelopeKey
	cfg.ownerClock = ownerClock
	cfg.ringStore = observedMembership{Membership: s, onMembers: n.recordMembers}
	cfg.Alert = onAlert

	runCtx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- Run(runCtx, cfg, clients) }()

	httpClient := &http.Client{Timeout: time.Minute}
	deadline := time.Now().Add(serveHangGuard)
	var epoch int64
	var startErr error
	for {
		select {
		case err := <-done:
			startErr = fmt.Errorf("node %s exited before serving: %v", n.address, err)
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
		cancel()
		select {
		case <-done:
		case <-time.After(serveHangGuard):
		}
		return startErr
	}

	n.mu.Lock()
	n.running = true
	n.ln = ln
	n.cancel = cancel
	n.done = done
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
	ln, cancel, done := n.ln, n.cancel, n.done
	n.running = false
	n.ln = nil
	n.cancel = nil
	n.done = nil
	n.mu.Unlock()

	// Closing the listener triggers p.fail in Run, bypassing p.leave and o.Handoff as a kill does.
	if kill {
		_ = ln.Close()
	} else {
		cancel()
	}
	select {
	case err := <-done:
		cancel()
		if kill && errors.Is(err, net.ErrClosed) {
			return nil
		}
		return err
	case <-time.After(serveHangGuard):
		cancel()
		return fmt.Errorf("node %s did not stop within %v", n.address, serveHangGuard)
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

	ps, _ := fakePubSub(t)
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

	lnA, lnB := listen(t), listen(t)
	storeCfg := serveConfig(lnA).Store
	s, err := store.New(db, storeCfg)
	if err != nil {
		t.Fatal(err)
	}

	nodeA := &serveNode{address: lnA.Addr().String()}
	nodeB := &serveNode{address: lnB.Addr().String()}
	nodes := map[string]*serveNode{
		nodeA.address: nodeA,
		nodeB.address: nodeB,
	}
	memberAddr := storetest.UniqueID("auditor")

	// Mark this server's members leaving and close any leftover leases after
	// every goroutine stops so a restarted server on the same database sees no
	// stale serving front doors or draining leases from this run.
	t.Cleanup(func() {
		for _, addr := range []string{nodeA.address, nodeB.address, memberAddr} {
			if _, err := s.Leave(ctx, addr); err != nil {
				t.Errorf("marking %s leaving: %v", addr, err)
			}
		}
		_, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL: `UPDATE tr_lease
				         SET state = 'closed',
				             fence_time = COALESCE(fence_time, expiry),
				             drained_by = COALESCE(drained_by, 'owner'),
				             closed_at = CURRENT_TIMESTAMP(),
				             close_kind = 'operator',
				             retire_at = CURRENT_TIMESTAMP()
				       WHERE owner_node IN (@a, @b) AND state != 'closed'`,
				Params: map[string]any{"a": nodeA.address, "b": nodeB.address},
			})
			return err
		})
		if err != nil {
			t.Errorf("closing leftover leases: %v", err)
		}
	})

	member := serveConfig(lnA)
	member.Admission = false
	member.Auditor = true
	member.Address = memberAddr
	member.Listener = nil
	member.Key = envelopeKey
	member.WriteSettles = true
	member.Ring = 5 * time.Minute
	member.auditorClock = clock
	member.Alert = onAlert
	auditorCtx, stopAuditor := context.WithCancel(context.Background())
	auditorDone := make(chan error, 1)
	go func() { auditorDone <- Run(auditorCtx, member, clients) }()
	t.Cleanup(func() {
		stopAuditor()
		select {
		case err := <-auditorDone:
			if err != nil {
				t.Errorf("stopping auditor %s: %v", member.Address, err)
			}
		case <-time.After(serveHangGuard):
			t.Errorf("auditor %s did not stop within %v", member.Address, serveHangGuard)
		}
	})

	// Registered after auditor cleanup so LIFO order stops admission nodes
	// first, then the auditor, then runs the database cleanup above.
	t.Cleanup(func() {
		for _, n := range []*serveNode{nodeA, nodeB} {
			if err := n.stop(false); err != nil {
				t.Errorf("stopping %s: %v", n.address, err)
			}
		}
	})

	if err := nodeA.start(ctx, lnA, s, clients, envelopeKey, clock, onAlert); err != nil {
		t.Fatal(err)
	}
	if err := nodeB.start(ctx, lnB, s, clients, envelopeKey, clock, onAlert); err != nil {
		t.Fatal(err)
	}

	// Wait until both admission nodes' ring watchers hold both serving front
	// doors so neither node can grant a split-view lease for the same shard.
	viewDeadline := time.Now().Add(serveHangGuard)
	for !(nodeA.seesAll(nodeA.address, nodeB.address) && nodeB.seesAll(nodeA.address, nodeB.address)) {
		if time.Now().After(viewDeadline) {
			t.Fatalf("admission nodes did not both observe both front doors within %v", serveHangGuard)
		}
		time.Sleep(50 * time.Millisecond)
	}

	auditorDeadline := time.Now().Add(serveHangGuard)
	for {
		select {
		case err := <-auditorDone:
			t.Fatalf("auditor %s exited before serving: %v", member.Address, err)
		default:
		}
		members, _, err := s.Members(ctx)
		serving := false
		if err == nil {
			for _, m := range members {
				if m.Address == member.Address && m.State == store.Serving && m.Live {
					serving = true
					break
				}
			}
		}
		if serving {
			break
		}
		if time.Now().After(auditorDeadline) {
			t.Fatalf("member %s did not serve within %v", member.Address, serveHangGuard)
		}
		time.Sleep(50 * time.Millisecond)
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
			if err := n.start(ctx, nil, s, clients, envelopeKey, clock, onAlert); err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true, "node": n.address})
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
		default:
			writeJSON(map[string]any{"ok": false, "error": fmt.Sprintf("unknown command %q", req.Cmd)})
		}
	}
	if err := scanner.Err(); err != nil {
		t.Fatalf("read stdin: %v", err)
	}
}
