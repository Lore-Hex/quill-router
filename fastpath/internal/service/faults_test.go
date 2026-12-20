package service

import (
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
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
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
	startNode := func(ln net.Listener) {
		cfg := config(ln)
		cfg.Auditor = false
		cfg.Alert = onAlert
		if setNode != nil {
			setNode(ln == b, &cfg)
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	// Start owner b and wait for its ring row before starting a so a's first
	// ring read already sees b and never grants a stray lease for b's shard.
	startNode(b)
	ringReader, err := store.New(db, config(b).Store)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, 20*time.Second, "owner b joined ring", func() (bool, error) {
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
		gw:          frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()},
		alerts: func() []string {
			alertMu.Lock()
			defer alertMu.Unlock()
			return slices.Clone(alerts)
		},
	}
}

// checkLeaseBooksWhole verifies that every expected request won once with its
// charge, every pack finished its work, the lease's books agree with the
// workspace's credit rows, and nothing was charged twice.
func checkLeaseBooksWhole(t *testing.T, ctx context.Context, s *store.Store, ws string,
	ref store.LeaseRef, wantCharges map[string]int64) {
	t.Helper()
	var totalCharge int64
	for _, c := range wantCharges {
		totalCharge += c
	}
	for auth, charge := range wantCharges {
		d, err := s.Disposition(ctx, auth)
		if err != nil {
			t.Fatalf("disposition of %s: %v", auth, err)
		}
		if d.Outcome != "settled" || !d.Cost.Valid || d.Cost.Int64 != charge {
			t.Fatalf("disposition of %s = %+v, want settled at %d", auth, d, charge)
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
			want, ok := wantCharges[w.AuthorizationID]
			if !ok {
				t.Fatalf("unexpected winner %+v in pack %d", w, p.CommitVersion)
			}
			if w.Kind != "settle" || w.Charge != want {
				t.Fatalf("winner %s in pack %d = (%s, %d), want (settle, %d)",
					w.AuthorizationID, p.CommitVersion, w.Kind, w.Charge, want)
			}
		}
	}
	if len(seen) != len(wantCharges) {
		t.Fatalf("saw %d distinct winners, want %d: %v", len(seen), len(wantCharges), seen)
	}
	for auth, n := range seen {
		if n != 1 {
			t.Fatalf("authorization %s won %d times, want 1", auth, n)
		}
	}
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatalf("read lease %v: %v", ref, err)
	}
	if lease.Consumed != totalCharge || lease.FaultUsage != 0 || lease.AuditFaultSeq.Valid || lease.GapSeq.Valid {
		t.Fatalf("lease books not whole: %+v, want consumed %d with no fault or gap", lease, totalCharge)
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

// settleLogGate intercepts Pub/Sub Publish calls for faultSettleTopic alone,
// leaving faultRecordTopic untouched. While held, calls wait until letGo is
// called or their own context reaches PublishDeadline.
type settleLogGate struct {
	direct pubsubpb.PublisherClient

	mu          sync.Mutex
	held        bool
	deliver     bool
	release     chan struct{}
	timedOut    []*pubsubpb.PublishRequest
	deadlineHit chan struct{}
	hitOnce     sync.Once
	blocked     int
}

func newSettleLogGate(direct pubsubpb.PublisherClient) *settleLogGate {
	return &settleLogGate{
		direct:      direct,
		release:     make(chan struct{}),
		deadlineHit: make(chan struct{}),
	}
}

func (g *settleLogGate) hold() {
	g.mu.Lock()
	g.held = true
	g.mu.Unlock()
}

func (g *settleLogGate) waitForDeadline(t *testing.T) {
	t.Helper()
	select {
	case <-g.deadlineHit:
	case <-time.After(time.Minute):
		t.Fatal("no settle-log publish hit its publish deadline while held")
	}
}

// letGo releases held publishes. When deliver is true, timed-out publishes are
// sent directly to pstest in arrival order before unblocking waiting and future
// calls so causal ordering on the ordering key is preserved. When deliver is
// false, timed-out publishes are dropped and waiting calls receive Unavailable.
func (g *settleLogGate) letGo(t *testing.T, deliver bool) {
	t.Helper()
	g.mu.Lock()
	saved := g.timedOut
	g.timedOut = nil
	g.deliver = deliver
	alreadyReleased := !g.held
	g.mu.Unlock()
	if alreadyReleased {
		return
	}
	if deliver {
		for _, req := range saved {
			if _, err := g.direct.Publish(context.Background(), req); err != nil {
				t.Fatalf("delivering held settle-log publish: %v", err)
			}
		}
	}
	g.mu.Lock()
	g.held = false
	close(g.release)
	g.mu.Unlock()
}

func (g *settleLogGate) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	pub, ok := req.(*pubsubpb.PublishRequest)
	if !ok || pub.GetTopic() != faultSettleTopic {
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	g.mu.Lock()
	held := g.held
	rel := g.release
	if held {
		g.blocked++
	}
	g.mu.Unlock()
	if !held {
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	select {
	case <-rel:
		g.mu.Lock()
		deliver := g.deliver
		g.mu.Unlock()
		if !deliver {
			return status.Error(codes.Unavailable, "settle log publish failed while held")
		}
		return invoker(ctx, method, req, reply, cc, opts...)
	case <-ctx.Done():
		g.mu.Lock()
		g.timedOut = append(g.timedOut, proto.Clone(pub).(*pubsubpb.PublishRequest))
		g.mu.Unlock()
		g.hitOnce.Do(func() { close(g.deadlineHit) })
		return ctx.Err()
	}
}

// TestSettleLogHeldPastPublishDeadline holds Pub/Sub Publish calls to the
// settle log past PublishDeadline while leaving the record topic open.
// Front-door settles must fall back to the drain log or return a retryable
// refusal, never answering Won while the log is held; after release and retry
// of any refusal, every request wins once and the lease's books are whole.
func TestSettleLogHeldPastPublishDeadline(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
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

			// Keep production's settle-log hedge (250ms) and front-door waits
			// while shrinking PublishDeadline to 1s so a held publish reaches
			// its deadline quickly without sleeping.
			tune := func(cfg *Config) {
				cfg.SettleHedge = Defaults().SettleHedge
				cfg.Store.PublishDeadline = time.Second
				cfg.Store.Skew = 200 * time.Millisecond
				cfg.Store.Grace = 3 * time.Second
				cfg.Owner.RenewEvery = 500 * time.Millisecond
				cfg.Runtime.CommitEvery = 200 * time.Millisecond
				cfg.Ticker.Every = 200 * time.Millisecond
				cfg.Pending.Every = 200 * time.Millisecond
			}
			cluster := startFaultCluster(t, db, ps, a, b,
				func(_ bool, cfg *Config) { tune(cfg) },
				func(cfg *Config) { tune(cfg) })
			// Registered after startFaultCluster so LIFO cleanup releases any
			// held publishes before node shutdown tries to hand off leases.
			t.Cleanup(func() { gate.letGo(t, false) })

			type reqSpec struct {
				name   string
				stream bool
				charge int64
				sealed string
				env    frontdoor.Envelope
				full   []byte
				digest [32]byte
			}
			specs := []reqSpec{
				{name: "r1", stream: false, charge: 30},
				{name: "r2", stream: false, charge: 55},
				{name: "s1", stream: true, charge: 35},
				{name: "s2", stream: true, charge: 60},
			}
			for i := range specs {
				spec := &specs[i]
				eventually(t, 20*time.Second, "admission of "+spec.name, func() (bool, error) {
					got, err := cluster.gw.Authorize(ctx, frontdoor.AuthorizeOf{
						Workspace: ws, Request: spec.name, Estimate: 40,
						Stream: spec.stream, Boot: []byte("boot"),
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
					ans, err := cluster.gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
						Envelope: spec.sealed, GatewaySeq: 1, Hash: hash[:],
						Usage: 10, Running: 25, Basis: []byte(`{"request":"` + spec.name + `","boot":"boot"}`),
					})
					if err != nil || ans.Status != frontdoor.Accepted {
						t.Fatalf("heartbeat of %s: %+v %v", spec.name, ans, err)
					}
				}
				spec.full = []byte(fmt.Sprintf(`{"request":%q,"boot":"boot","charge":%d}`, spec.name, spec.charge))
				spec.digest = sha256.Sum256(spec.full)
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

			// Wait until the streams' heartbeats are committed in tr_lease_hold
			// so the settle log is proven healthy before holding it.
			eventually(t, 20*time.Second, "stream heartbeats committed before hold", func() (bool, error) {
				loaded, err := s.Load(ctx, ref)
				return err == nil && len(loaded.Holds) == 2, err
			})

			// Hold every publish to the settle log from this point on.
			gate.hold()

			var toRetry []reqSpec
			for _, spec := range specs {
				ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
					Envelope: spec.sealed, Charge: spec.charge, Full: spec.full,
					Money: []byte(fmt.Sprintf(`{"cost":%d}`, spec.charge)),
				})
				if err != nil {
					toRetry = append(toRetry, spec)
					continue
				}
				switch ans.Status {
				case frontdoor.Recorded:
					// Recorded in tr_lease_drain while the settle log is held.
				case frontdoor.Retry, frontdoor.Failed:
					toRetry = append(toRetry, spec)
				case frontdoor.Won:
					t.Fatalf("settle of %s answered Won while settle log was held: %+v", spec.name, ans)
				default:
					t.Fatalf("settle of %s answered unexpected status %s: %+v", spec.name, ans.Status, ans)
				}
			}

			// Wait until at least one publish to settle-log hits PublishDeadline
			// and confirm the record topic still stages every full record while
			// the settle log stays held.
			gate.waitForDeadline(t)
			keys := make([]store.StagedKey, len(specs))
			for i, spec := range specs {
				keys[i] = store.StagedKey{AuthorizationID: spec.env.Auth, Digest: spec.digest[:]}
			}
			eventually(t, 20*time.Second, "full records staged while settle log is held", func() (bool, error) {
				staged, err := s.ReadStagedBatch(ctx, keys...)
				return err == nil && len(staged) == len(specs), err
			})

			// Let the settle log go, either delivering or failing the held calls.
			gate.letGo(t, deliverHeld)

			for _, spec := range toRetry {
				eventually(t, 20*time.Second, "retry of refused settle "+spec.name, func() (bool, error) {
					ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
						Envelope: spec.sealed, Charge: spec.charge, Full: spec.full,
						Money: []byte(fmt.Sprintf(`{"cost":%d}`, spec.charge)),
					})
					if err != nil {
						return false, nil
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

			wantCharges := map[string]int64{}
			for _, spec := range specs {
				wantCharges[spec.env.Auth] = spec.charge
			}
			eventually(t, 30*time.Second, "all settles booked and packs finished", func() (bool, error) {
				for auth, charge := range wantCharges {
					d, err := s.Disposition(ctx, auth)
					if err != nil || d.Outcome != "settled" || !d.Cost.Valid || d.Cost.Int64 != charge {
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
				if done < len(specs) {
					return false, nil
				}
				loaded, err := s.Load(ctx, ref)
				return err == nil && len(loaded.Holds) == 0, err
			})

			checkLeaseBooksWhole(t, ctx, s, ws, ref, wantCharges)
			if got := cluster.alerts(); len(got) != 0 {
				t.Fatalf("expected no auditor alerts, got %v", got)
			}
		})
	}
}

// TestAuditorStoppedThenStarted stops the auditor, settles requests meanwhile,
// advances a movable clock across four simulated minutes to verify the
// auditor-lag figure grows past its 120s page threshold, then starts a new
// auditor member and checks recovery: lag drops back under the threshold, every
// lease record is written once, and no winner is booked twice.
func TestAuditorStoppedThenStarted(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	// Threshold of fastpath_auditor_lag in infra/fastpath_alerts.tf and
	// docs/runbooks/fastpath-alerts.md.
	const lagThreshold = 120 * time.Second

	t.Run("real_members_recovery", func(t *testing.T) {
		endsWithinAMinute(t)
		ctx := context.Background()
		db, err := emulator.Database(ctx, storetest.UniqueID("audlag")[:20], nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(db.Close)

		ps, srv := fakePubSub(t)
		var clockOffset atomic.Int64
		var clockMu sync.Mutex
		var lastNow time.Time
		nowFunc := func() time.Time {
			clockMu.Lock()
			defer clockMu.Unlock()
			now := time.Now().Add(time.Duration(clockOffset.Load()))
			if !now.After(lastNow) {
				now = lastNow.Add(time.Nanosecond)
			}
			lastNow = now
			return now
		}
		srv.SetTimeNowFunc(nowFunc)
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
		ws := ownedBy(t, db, b, a, b)
		tune := func(cfg *Config) {
			cfg.Runtime.CommitEvery = 200 * time.Millisecond
			cfg.Ticker.Every = 200 * time.Millisecond
			cfg.Pending.Every = 200 * time.Millisecond
		}
		cluster := startFaultCluster(t, db, ps, a, b,
			func(_ bool, cfg *Config) { tune(cfg) },
			func(cfg *Config) { tune(cfg) })

		s, err := store.New(db, config(a).Store)
		if err != nil {
			t.Fatal(err)
		}

		// Settle one request while the first auditor runs so the lease is open
		// and the starting lag is zero.
		sealed0, env0 := admitted(t, cluster.gw, ws, "r0", b)
		ans0, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: sealed0, Charge: 25,
			Full:  []byte(`{"request":"r0","boot":"boot","charge":25}`),
			Money: []byte(`{"cost":25}`),
		})
		if err != nil || ans0.Status != frontdoor.Won || ans0.Charge != 25 {
			t.Fatalf("warmup settle r0: %+v %v", ans0, err)
		}
		ref := store.LeaseRef{Workspace: ws, LeaseID: env0.Lease}
		eventually(t, 30*time.Second, "warmup settle acked and booked", func() (bool, error) {
			d, err := s.Disposition(ctx, env0.Auth)
			if err != nil || d.Outcome != "settled" || !d.Cost.Valid || d.Cost.Int64 != 25 {
				return false, err
			}
			_, unacked := oldestUnackedAge(nowFunc())
			return unacked == 0, nil
		})
		if age, unacked := oldestUnackedAge(nowFunc()); age >= lagThreshold || unacked != 0 {
			t.Fatalf("before stopping auditor: age=%v unacked=%d, want 0", age, unacked)
		}

		// Stop the only auditor member, then settle four requests meanwhile.
		cluster.stopAuditor()

		wantCharges := map[string]int64{env0.Auth: 25}
		for i, charge := range []int64{30, 45, 50, 60} {
			name := fmt.Sprintf("r%d", i+1)
			sealed, env := admitted(t, cluster.gw, ws, name, b)
			if env.Lease != ref.LeaseID {
				t.Fatalf("%s admitted on lease %s, want %s", name, env.Lease, ref.LeaseID)
			}
			ans, err := cluster.gw.Settle(ctx, frontdoor.SettleOf{
				Envelope: sealed, Charge: charge,
				Full:  []byte(fmt.Sprintf(`{"request":%q,"boot":"boot","charge":%d}`, name, charge)),
				Money: []byte(fmt.Sprintf(`{"cost":%d}`, charge)),
			})
			if err != nil || ans.Status != frontdoor.Won || ans.Charge != charge {
				t.Fatalf("settle %s while auditor stopped: %+v %v", name, ans, err)
			}
			wantCharges[env.Auth] = charge
		}

		// Move the clock forward across four minutes without waiting in real
		// time and check that oldest_unacked_message_age grows monotonically
		// past the 120s alert threshold.
		var prevAge time.Duration
		for _, step := range []time.Duration{
			time.Minute,
			2*time.Minute + 10*time.Second,
			3*time.Minute + 20*time.Second,
			4 * time.Minute,
		} {
			clockOffset.Store(int64(step))
			age, unacked := oldestUnackedAge(nowFunc())
			if unacked < 4 {
				t.Fatalf("at +%v: unacked settle-log messages = %d, want at least 4", step, unacked)
			}
			if age <= prevAge {
				t.Fatalf("at +%v: oldest unacked age %v did not grow past %v", step, age, prevAge)
			}
			if step > lagThreshold && age <= lagThreshold {
				t.Fatalf("at +%v: oldest unacked age %v did not cross %v threshold", step, age, lagThreshold)
			}
			prevAge = age
		}

		// Start a replacement auditor member and wait for it to catch up.
		var alert2Mu sync.Mutex
		var alerts2 []string
		member2 := config(a)
		tune(&member2)
		member2.Admission, member2.Address, member2.Listener = false, storetest.UniqueID("auditor2"), nil
		member2.Alert = func(subject, what string) {
			alert2Mu.Lock()
			alerts2 = append(alerts2, what+": "+subject)
			alert2Mu.Unlock()
		}
		start(t, member2, Clients{Spanner: db, PubSub: ps})

		eventually(t, 30*time.Second, "new auditor member caught up and drained lag", func() (bool, error) {
			age, unacked := oldestUnackedAge(nowFunc())
			if unacked != 0 || age >= lagThreshold {
				return false, nil
			}
			for auth, charge := range wantCharges {
				d, err := s.Disposition(ctx, auth)
				if err != nil || d.Outcome != "settled" || !d.Cost.Valid || d.Cost.Int64 != charge {
					return false, err
				}
			}
			packs, _, err := s.LoadWinners(ctx, ref)
			if err != nil {
				return false, err
			}
			done := 0
			for _, p := range packs {
				if !p.WorkDoneAt.Valid {
					return false, nil
				}
				done += len(p.Winners)
			}
			return done == len(wantCharges), nil
		})

		if age, unacked := oldestUnackedAge(nowFunc()); age >= lagThreshold || unacked != 0 {
			t.Fatalf("after recovery: age=%v unacked=%d, want 0 under %v", age, unacked, lagThreshold)
		}

		// Verify tr_lease_record has exact generation and activity rows once
		// per settled request, with matching outcome and cost.
		gotRecords := map[string]map[string]int64{}
		totalRows := 0
		if err := db.Single().Query(ctx, spanner.Statement{
			SQL:    "SELECT authorization_id, kind, outcome, cost FROM tr_lease_record WHERE workspace_id = @w",
			Params: map[string]any{"w": ws},
		}).Do(func(row *spanner.Row) error {
			var auth, kind, outcome string
			var cost spanner.NullInt64
			if err := row.Columns(&auth, &kind, &outcome, &cost); err != nil {
				return err
			}
			totalRows++
			if outcome != "settled" || !cost.Valid {
				return fmt.Errorf("record (%s, %s) has outcome=%q cost=%+v", auth, kind, outcome, cost)
			}
			if gotRecords[auth] == nil {
				gotRecords[auth] = map[string]int64{}
			}
			gotRecords[auth][kind] = cost.Int64
			return nil
		}); err != nil {
			t.Fatalf("query tr_lease_record: %v", err)
		}
		if totalRows != 2*len(wantCharges) {
			t.Fatalf("tr_lease_record row count = %d, want %d", totalRows, 2*len(wantCharges))
		}
		for auth, want := range wantCharges {
			kinds := gotRecords[auth]
			if len(kinds) != 2 || kinds["generation"] != want || kinds["activity"] != want {
				t.Fatalf("tr_lease_record for %s = %v, want generation=%d and activity=%d", auth, kinds, want, want)
			}
		}

		checkLeaseBooksWhole(t, ctx, s, ws, ref, wantCharges)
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

		count, _, ageMs := rt.PendingSnapshot(clock.now())
		if count != 0 || ageMs != 0 {
			t.Fatalf("after recovery: PendingSnapshot count=%d ageMs=%d, want 0 and 0", count, ageMs)
		}
		tl := rt.TakeTally(clock.now().Truncate(time.Minute), clock.now(), 60, false)
		if tl.PendingCount != 0 || tl.OldestDeliveryAgeMs != 0 {
			t.Fatalf("after recovery: TakeTally pending=%d oldest_delivery_age_ms=%d, want 0 and 0",
				tl.PendingCount, tl.OldestDeliveryAgeMs)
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
