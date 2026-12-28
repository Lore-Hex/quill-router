package service

import (
	"context"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// stallingRing is the ring's store, whose join or read of the members
// stalls when told to: until its context ends, or, deaf to it, until
// released. Its heartbeats are written at once.
type stallingRing struct {
	stallJoin, stallMembers bool
	// deaf, when set, is what a stalled call waits for instead of its
	// context.
	deaf <-chan struct{}
	// failJoin, when set, is what the join fails with.
	failJoin error
}

func (r *stallingRing) stall(ctx context.Context, stalls bool) error {
	switch {
	case !stalls:
		return nil
	case r.deaf != nil:
		<-r.deaf
		return errors.New("released")
	}
	<-ctx.Done()
	return ctx.Err()
}

func (r *stallingRing) Join(ctx context.Context, address string, roles []string) (int64, time.Time, error) {
	if err := r.stall(ctx, r.stallJoin); err != nil {
		return 0, time.Time{}, err
	}
	if r.failJoin != nil {
		return 0, time.Time{}, r.failJoin
	}
	return 1, time.Now(), nil
}

func (r *stallingRing) Heartbeat(context.Context, string, int64, string) (bool, time.Time, error) {
	return true, time.Now(), nil
}

func (r *stallingRing) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	if err := r.stall(ctx, r.stallMembers); err != nil {
		return nil, time.Time{}, err
	}
	return []store.Member{{Address: "a", Epoch: 1, Roles: []string{"auditor"}, State: store.Serving, Live: true}},
		time.Now(), nil
}

// startConfig is a process's configuration for the start's tests: its
// ring's store the one given, its Spanner calls' deadline short, and its
// session warm at once.
func startConfig(t *testing.T, admission bool, r *stallingRing) Config {
	cfg := Defaults()
	cfg.Admission, cfg.Auditor, cfg.Address = admission, !admission, "127.0.0.1:1"
	cfg.ringStore, cfg.startDeadline = r, 100*time.Millisecond
	cfg.warm = func() error { return nil }
	if admission {
		ln := bufconn.Listen(1 << 10)
		t.Cleanup(func() { _ = ln.Close() })
		cfg.Listener = ln
	}
	return cfg
}

// startPart starts the process as Run does, with no Spanner client or
// Pub/Sub behind it: a start that gets past its session and its ring calls
// would fail, so these tests stall one of them.
func startPart(p *parts, cfg Config) {
	p.start(p.caller, cfg, Clients{}, nil, nil, nil)
}

// TestAStartWhoseRingCallStallsFails: the ring row's join, the auditor
// member's or the admission node's, and the admission node's first read of
// the members, each stalled until its context ends, fail the start within
// StartDeadline, so that the process exits and systemd starts it again,
// though Run's context has no deadline.
func TestAStartWhoseRingCallStallsFails(t *testing.T) {
	for _, tc := range []struct {
		name      string
		admission bool
		ring      stallingRing
		what      string
	}{
		{"an auditor member's join", false, stallingRing{stallJoin: true}, "joining the ring"},
		{"an admission node's join", true, stallingRing{stallJoin: true}, "joining the ring"},
		{"an admission node's read of the members", true, stallingRing{stallMembers: true}, "reading the members"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				cfg := startConfig(t, tc.admission, &tc.ring)
				ctx, cancel := context.WithCancel(context.Background())
				done := make(chan error, 1)
				finished := make(chan struct{})
				began := time.Now()
				go func() {
					defer close(finished)
					done <- lifecycle(ctx, func(p *parts) { startPart(p, cfg) })
				}()
				defer func() { <-finished }()
				defer cancel()
				time.Sleep(cfg.startDeadline - 1)
				synctest.Wait()
				select {
				case err := <-done:
					t.Fatalf("a start ended before its deadline (%v): %v", time.Since(began), err)
				default:
				}
				time.Sleep(1)
				synctest.Wait()
				select {
				case err := <-done:
					if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), tc.what) {
						t.Fatalf("a start whose call stalled: %v", err)
					}
				default:
					t.Fatalf("the start did not end at its deadline (%v)", cfg.startDeadline)
				}
				if took := time.Since(began); took != cfg.startDeadline {
					t.Fatalf("the start ended after %v, want %v", took, cfg.startDeadline)
				}
			})
		})
	}
	if StartDeadline != 15*time.Second || StartStall != 4*StartDeadline {
		t.Fatalf("StartDeadline is %v and StartStall %v", StartDeadline, StartStall)
	}
}

// TestAStartDeafToItsDeadlineExits: a join that does not heed its context
// holds the start past StartStall, which fails the process, so the edge
// answers the balancer that it no longer serves, and the process exits
// with code 1 within FailStop though the join still holds it.
func TestAStartDeafToItsDeadlineExits(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		openRelease := sync.OnceFunc(func() { close(release) })
		cfg := startConfig(t, false, &stallingRing{stallJoin: true, deaf: release})
		exited := make(chan int, 2)
		cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond,
			300*time.Millisecond
		started := make(chan *parts, 1)
		done := make(chan error, 1)
		finished := make(chan struct{})
		began := time.Now()
		go func() {
			defer close(finished)
			done <- lifecycle(context.Background(), func(p *parts) {
				started <- p
				startPart(p, cfg)
			})
		}()
		defer func() { <-finished }()
		defer openRelease()
		synctest.Wait()
		var p *parts
		select {
		case p = <-started:
		default:
			t.Fatal("the start did not begin")
		}
		time.Sleep(400*time.Millisecond - 1)
		synctest.Wait()
		select {
		case code := <-exited:
			t.Fatalf("exited early with %d after %v, want 400ms", code, time.Since(began))
		default:
		}
		time.Sleep(1)
		synctest.Wait()
		select {
		case code := <-exited:
			if code != 1 || time.Since(began) != 400*time.Millisecond {
				t.Fatalf("exited with %d after %v, want 1 after 400ms", code, time.Since(began))
			}
		default:
			t.Fatal("the process did not exit: its start had no limit")
		}
		if p.serving() {
			t.Fatal("the edge answers serving with the start stalled past its limit")
		}
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the start ended though its join is deaf: %v", err)
		default:
		}
		beganDone := time.Now()
		openRelease()
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, ErrStartStalled) {
				t.Fatalf("a stalled start: %v", err)
			}
		default:
			t.Fatal("the start did not finish after release")
		}
		if took := time.Since(beganDone); took != 0 {
			t.Fatalf("the start finished %v after release, want 0", took)
		}
	})
}

// TestAStartWhoseCallsAnswerRuns is the positive control: a session, a
// ring and a switch read that answer at once start the parts, which run on
// well past WarmStall and StartStall, serving, and stop cleanly when the
// process does.
func TestAStartWhoseCallsAnswerRuns(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		cfg := startConfig(t, false, &stallingRing{})
		exited := make(chan int, 2)
		cfg.Exit, cfg.failStop, cfg.startStall, cfg.warmStall = func(code int) { exited <- code },
			100*time.Millisecond, 200*time.Millisecond, 200*time.Millisecond
		sw := &workspaceSwitch{every: time.Second, clock: time.Now,
			read: func(context.Context) (map[string]bool, time.Time, error) {
				return map[string]bool{"w": true}, time.Now(), nil
			}}
		ctx, cancel := context.WithCancel(context.Background())
		started := make(chan *parts, 1)
		done := make(chan error, 1)
		finished := make(chan struct{})
		go func() {
			defer close(finished)
			done <- lifecycle(ctx, func(p *parts) {
				p.exit, p.failStop = cfg.Exit, cfg.failStop
				if err := p.watch(cfg.warmStall, ErrWarmStalled, cfg.warm); err != nil {
					p.startFailed(ctx, err)
					return
				}
				defer p.watching(cfg.startStall, ErrStartStalled)()
				node, err := p.join(cfg, nil)
				if err != nil {
					p.startFailed(ctx, err)
					return
				}
				p.stop(node.Stop)
				members, err := p.watchMembers(cfg, nil)
				if err != nil {
					p.startFailed(ctx, err)
					return
				}
				p.stop(members.Stop)
				if err := p.readSwitch(cfg, sw); err != nil {
					p.startFailed(ctx, err)
					return
				}
				if view, _ := members.View(); node.Epoch() != 1 || len(view.Members) != 1 || !sw.Enabled("w") {
					p.startFailed(ctx, errors.New("the start's reads were not kept"))
					return
				}
				p.run("part", func(ctx context.Context) error {
					<-ctx.Done()
					return nil
				})
				started <- p
			})
		}()
		defer func() { <-finished }()
		defer cancel()
		synctest.Wait()
		var p *parts
		select {
		case p = <-started:
		case err := <-done:
			t.Fatalf("a start whose calls answered: %v", err)
		default:
			t.Fatal("a start whose calls answered did not start")
		}
		time.Sleep(3 * cfg.startStall)
		synctest.Wait()
		if !p.serving() {
			t.Fatalf("a process that started is not serving: %v", p.ctx.Err())
		}
		select {
		case code := <-exited:
			t.Fatalf("a process that started exited with %d", code)
		default:
		}
		beganStop := time.Now()
		cancel()
		synctest.Wait()
		select {
		case err := <-done:
			if err != nil {
				t.Fatalf("a process that started stopped with %v", err)
			}
		default:
			t.Fatal("a process that started did not stop")
		}
		if took := time.Since(beganStop); took != 0 {
			t.Fatalf("a process that started stopped after %v, want 0", took)
		}
	})
}

// TestADeafWarmupExits: warming the Spanner client's session, Run's first
// call, deaf to its own deadline, fails the process past WarmStall, so the
// node answers that it does not serve, and the process exits with code 1
// within FailStop though the warming still holds it.
func TestADeafWarmupExits(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		openRelease := sync.OnceFunc(func() { close(release) })
		cfg := startConfig(t, true, &stallingRing{})
		cfg.warm = func() error {
			<-release // as a read that does not heed its deadline
			return errors.New("released")
		}
		exited := make(chan int, 2)
		cfg.Exit, cfg.failStop, cfg.warmStall = func(code int) { exited <- code }, 100*time.Millisecond,
			300*time.Millisecond
		started := make(chan *parts, 1)
		done := make(chan error, 1)
		finished := make(chan struct{})
		began := time.Now()
		go func() {
			defer close(finished)
			done <- lifecycle(context.Background(), func(p *parts) {
				started <- p
				startPart(p, cfg)
			})
		}()
		defer func() { <-finished }()
		defer openRelease()
		synctest.Wait()
		var p *parts
		select {
		case p = <-started:
		default:
			t.Fatal("the start did not begin")
		}
		time.Sleep(400*time.Millisecond - 1)
		synctest.Wait()
		select {
		case code := <-exited:
			t.Fatalf("exited early with %d after %v, want 400ms", code, time.Since(began))
		default:
		}
		time.Sleep(1)
		synctest.Wait()
		select {
		case code := <-exited:
			if code != 1 || time.Since(began) != 400*time.Millisecond {
				t.Fatalf("exited with %d after %v, want 1 after 400ms", code, time.Since(began))
			}
		default:
			t.Fatal("the process did not exit: its session's warming had no limit")
		}
		if p.serving() {
			t.Fatal("the node answers serving with its session's warming stalled past its limit")
		}
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the start ended though its warming is deaf: %v", err)
		default:
		}
		beganDone := time.Now()
		openRelease()
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, ErrWarmStalled) {
				t.Fatalf("a stalled warming: %v", err)
			}
		default:
			t.Fatal("the start did not finish after release")
		}
		if took := time.Since(beganDone); took != 0 {
			t.Fatalf("the start finished %v after release, want 0", took)
		}
		if WarmStall != store.WarmSessionWait+StartDeadline || WarmStall+StartStall+FailStop >= 4*time.Minute {
			t.Fatalf("WarmStall is %v", WarmStall)
		}
	})
}

// TestAStalledSwitchReadEndsWithinItsDeadline: the first read of the
// switch, stalled until its context ends, returns within StartDeadline,
// and the admission node goes on to serve, admitting for no workspace
// until a later read succeeds.
func TestAStalledSwitchReadEndsWithinItsDeadline(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		cfg := startConfig(t, false, &stallingRing{})
		sw := &workspaceSwitch{every: time.Second, clock: time.Now,
			read: func(ctx context.Context) (map[string]bool, time.Time, error) {
				<-ctx.Done()
				return nil, time.Time{}, ctx.Err()
			}}
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		finished := make(chan struct{})
		began := time.Now()
		go func() {
			defer close(finished)
			_ = lifecycle(ctx, func(p *parts) {
				done <- p.readSwitch(cfg, sw)
			})
		}()
		defer func() { <-finished }()
		defer cancel()
		time.Sleep(cfg.startDeadline - 1)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the switch's first read ended before its deadline (%v): %v", time.Since(began), err)
		default:
		}
		time.Sleep(1)
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, context.DeadlineExceeded) || sw.Enabled("w") {
				t.Fatalf("a stalled read of the switch: %v", err)
			}
		default:
			t.Fatalf("the switch's first read did not end at its deadline (%v)", cfg.startDeadline)
		}
		if took := time.Since(began); took != cfg.startDeadline {
			t.Fatalf("the switch's first read ended after %v, want %v", took, cfg.startDeadline)
		}
	})
}

// asksPubSub is a client whose Pub/Sub answers what a subscription is as answer
// says, and nothing else: no connection is made.
func asksPubSub(t *testing.T, answer func(ctx context.Context, subscription string) (*pubsubpb.Subscription, error)) *pubsub.Client {
	t.Helper()
	conn, err := grpc.NewClient("passthrough:none", grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithUnaryInterceptor(func(ctx context.Context, method string, req, reply any, _ *grpc.ClientConn,
			_ grpc.UnaryInvoker, _ ...grpc.CallOption) error {
			ask, ok := req.(*pubsubpb.GetSubscriptionRequest)
			if !ok {
				return status.Error(codes.Unimplemented, method)
			}
			sub, err := answer(ctx, ask.GetSubscription())
			if err == nil {
				proto.Merge(reply.(proto.Message), sub)
			}
			return err
		}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	client, err := pubsub.NewClient(context.Background(), "spike", option.WithGRPCConn(conn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

// rangedConfig is startConfig's auditor member given its region's range, with
// the names of config.
func rangedConfig(t *testing.T, r *stallingRing) Config {
	cfg := startConfig(t, false, r)
	cfg.RegionRange = netip.MustParsePrefix("127.0.0.0/8")
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
		"projects/spike/subscriptions/stager"
	return cfg
}

// TestANodeWithARangeReadsWhatItPublishes: a node with a range takes its ring
// row only when Pub/Sub says that each of its subscriptions reads the topic it
// publishes to, both by their whole names, and the settle log's in order. One
// without a range, or that reads neither, does not ask.
func TestANodeWithARangeReadsWhatItPublishes(t *testing.T) {
	const topics, subs = "projects/spike/topics/", "projects/spike/subscriptions/"
	type sub struct {
		topic   string
		ordered bool
		err     error
	}
	past := errors.New("past the subscriptions")
	log, records := sub{topic: topics + "settle-log", ordered: true}, sub{topic: topics + "records"}
	first, both := []string{subs + "auditor"}, []string{subs + "auditor", subs + "stager"}
	for _, tc := range []struct {
		name            string
		auditor, stager sub    // what the settle log's and the records' are
		want            string // what the start fails with; empty is past's
		asked           []string
	}{
		{"its own", log, records, "", both},
		{"records in order", log, sub{topic: topics + "records", ordered: true}, "", both},
		{"another settle log", sub{topic: topics + "settle-log-us-east4", ordered: true}, records,
			subs + "auditor reads " + topics + "settle-log-us-east4, not " + topics + "settle-log", first},
		{"another record topic", log, sub{topic: topics + "records-us-east4"},
			subs + "stager reads " + topics + "records-us-east4, not " + topics + "records", both},
		{"each other's", sub{topic: topics + "records", ordered: true}, sub{topic: topics + "settle-log"},
			subs + "auditor reads " + topics + "records, not " + topics + "settle-log", first},
		{"another project's settle log", sub{topic: "projects/other/topics/settle-log", ordered: true}, records,
			subs + "auditor reads projects/other/topics/settle-log, not " + topics + "settle-log", first},
		{"another project's record topic", log, sub{topic: "projects/other/topics/records"},
			subs + "stager reads projects/other/topics/records, not " + topics + "records", both},
		{"a topic that is no more", log, sub{topic: "_deleted-topic_"},
			subs + "stager reads _deleted-topic_, not " + topics + "records", both},
		{"no order", sub{topic: topics + "settle-log"}, records, subs + "auditor reads " + topics + "settle-log in no order", first},
		{"no such subscription", sub{err: status.Error(codes.NotFound, "none")}, records, "what " + subs + "auditor reads: ", first},
		{"no such second one", log, sub{err: status.Error(codes.NotFound, "none")}, "what " + subs + "stager reads: ", both},
		{"no leave to ask", sub{err: status.Error(codes.PermissionDenied, "refused")}, records, "what " + subs + "auditor reads: ", first},
	} {
		for _, node := range []struct {
			name                       string
			ranged, admission, auditor bool
			region, end                string // its region, and the end of that one's names
		}{
			{"an auditor", true, false, true, "us-central1", ""},
			{"both roles", true, true, true, "us-central1", ""}, // as each node runs
			{"both roles of the second region", true, true, true, "us-east4", "-us-east4"},
			{"no range", false, true, true, "us-central1", ""},
			{"no range in the second region", false, true, true, "us-east4", "-us-east4"},
			{"no auditor", true, true, false, "us-central1", ""},
		} {
			t.Run(tc.name+"/"+node.name, func(t *testing.T) {
				// As its region has it; and what the first region finds with the
				// second's name, the second finds with the first's.
				named := func(name string) string {
					return regexp.MustCompile(`(settle-log|records|auditor|stager)(-us-east4)?\b`).ReplaceAllStringFunc(name, func(one string) string {
						own, others := strings.CutSuffix(one, "-us-east4")
						if others == (node.end == "") {
							return own + "-us-east4"
						}
						return own
					})
				}
				var asked []string
				client := asksPubSub(t, func(_ context.Context, subscription string) (*pubsubpb.Subscription, error) {
					asked = append(asked, subscription)
					is, ok := map[string]sub{named(subs + "auditor"): tc.auditor, named(subs + "stager"): tc.stager}[subscription]
					if !ok {
						t.Errorf("Pub/Sub was asked about %q", subscription)
					}
					return &pubsubpb.Subscription{Name: subscription, Topic: named(is.topic), EnableMessageOrdering: is.ordered}, is.err
				})
				cfg := rangedConfig(t, &stallingRing{failJoin: past})
				cfg.startDeadline, cfg.Region = hang, node.region
				cfg.SettleTopic, cfg.RecordTopic = named(cfg.SettleTopic), named(cfg.RecordTopic)
				cfg.SettleSubscription, cfg.RecordSubscription = named(cfg.SettleSubscription), named(cfg.RecordSubscription)
				if !node.ranged {
					cfg.RegionRange = netip.Prefix{}
				}
				if node.admission {
					ln := bufconn.Listen(1 << 10)
					t.Cleanup(func() { _ = ln.Close() })
					cfg.Admission, cfg.Auditor, cfg.Listener = true, node.auditor, ln
				}
				want, wantAsked := named(tc.want), []string{}
				if asks := node.ranged && node.auditor; asks {
					for _, name := range tc.asked {
						wantAsked = append(wantAsked, named(name))
					}
				} else {
					want = ""
				}
				if want != "" {
					// An edge that cannot start: the node is refused before it
					// tries.
					cfg.Edge.Address, cfg.Edge.Upstream = "127.0.0.1:0", "ftp://none"
				}
				err := lifecycle(t.Context(), func(p *parts) { p.start(p.caller, cfg, Clients{PubSub: client}, nil, nil, nil) })
				switch {
				case want == "" && !errors.Is(err, past):
					t.Errorf("the start failed with %v, want it at its ring row", err)
				case want != "" && (err == nil || errors.Is(err, past) || !strings.Contains(err.Error(), want)):
					t.Errorf("the start failed with %v, want %q", err, want)
				}
				if !slices.Equal(asked, wantAsked) {
					t.Errorf("Pub/Sub was asked about %q, want %q", asked, wantAsked)
				}
			})
		}
	}
}

// TestAStartStoppedAsItAsksPubSubEndsCleanly: a stop while the node waits to
// hear what its subscriptions read, or before it asks, is no failure.
func TestAStartStoppedAsItAsksPubSubEndsCleanly(t *testing.T) {
	for _, before := range []bool{false, true} {
		ctx, cancel := context.WithCancel(t.Context())
		if before {
			cancel()
		}
		client := asksPubSub(t, func(call context.Context, _ string) (*pubsubpb.Subscription, error) {
			cancel()
			<-call.Done()
			return nil, status.FromContextError(call.Err()).Err()
		})
		cfg := rangedConfig(t, &stallingRing{failJoin: errors.New("past the subscriptions")})
		cfg.startDeadline = hang
		err := lifecycle(ctx, func(p *parts) { p.start(p.caller, cfg, Clients{PubSub: client}, nil, nil, nil) })
		cancel()
		if err != nil {
			t.Errorf("stopped before it asked %v: %v", before, err)
		}
	}
}

// TestAnAskOfPubSubIsBounded: Pub/Sub's two answers are waited for until one
// StartDeadline, whichever does not come. The second has what the first, which
// takes most of it here, has left. A call that is deaf to it fails the process
// at StartStall, which exits within FailStop.
func TestAnAskOfPubSubIsBounded(t *testing.T) {
	for _, tc := range []struct{ first, deaf bool }{{false, false}, {false, true}, {true, false}, {true, true}} {
		first, deaf := tc.first, tc.deaf
		t.Run(fmt.Sprintf("the first %v, deaf %v", first, deaf), func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				release := make(chan struct{})
				openRelease := sync.OnceFunc(func() { close(release) })
				cfg := rangedConfig(t, &stallingRing{failJoin: errors.New("past the subscriptions")})
				client := asksPubSub(t, func(ctx context.Context, subscription string) (*pubsubpb.Subscription, error) {
					if subscription == cfg.SettleSubscription && !first {
						time.Sleep(cfg.startDeadline * 3 / 4)
						return &pubsubpb.Subscription{Topic: cfg.SettleTopic, EnableMessageOrdering: true}, nil
					}
					if deaf {
						<-release
						return nil, status.Error(codes.Canceled, "released")
					}
					<-ctx.Done()
					return nil, status.FromContextError(ctx.Err()).Err()
				})
				exited := make(chan int, 2)
				cfg.Exit, cfg.failStop, cfg.startStall = func(code int) { exited <- code }, 100*time.Millisecond, 300*time.Millisecond
				done := make(chan error, 1)
				go func() {
					done <- lifecycle(t.Context(), func(p *parts) { p.start(p.caller, cfg, Clients{PubSub: client}, nil, nil, nil) })
				}()
				defer openRelease()
				began, within := time.Now(), cfg.startDeadline
				if deaf {
					within = cfg.startStall + cfg.failStop
				}
				time.Sleep(within - 1)
				synctest.Wait()
				if len(done) != 0 || len(exited) != 0 {
					t.Fatalf("the start ended before %v", within)
				}
				time.Sleep(1)
				synctest.Wait()
				if deaf {
					if len(exited) != 1 || <-exited != 1 {
						t.Fatalf("the process did not exit with 1 within %v", time.Since(began))
					}
					openRelease()
					synctest.Wait()
				}
				if len(done) != 1 {
					t.Fatalf("the start had not ended after %v", time.Since(began))
				}
				err := <-done
				if deaf && !errors.Is(err, ErrStartStalled) ||
					!deaf && (err == nil || !strings.Contains(err.Error(), "asking what its subscriptions read")) {
					t.Fatalf("the start failed with %v", err)
				}
			})
		})
	}
}
