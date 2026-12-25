package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/pubsub/v2/pstest"
	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func endsWithinAMinute(t *testing.T) {
	guard := time.AfterFunc(time.Minute, func() { panic(t.Name() + " is not over after a minute") })
	t.Cleanup(func() { guard.Stop() })
}

// The service's tests run on the Spanner emulator, as the store's do
// (fastpath/README.md), and on Pub/Sub's test server; without the emulator
// they skip.
var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "service tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "service tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "service tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

var key = bytes.Repeat([]byte("k"), frontdoor.MinKeySize)

// pubSub is Pub/Sub's test server with the spike's topics and the
// auditor's subscriptions, the settle log's ordered by key.
func pubSub(t *testing.T) *pubsub.Client {
	t.Helper()
	client, _ := fakePubSub(t)
	return client
}

// fakePubSub is pubSub with its server.
func fakePubSub(t *testing.T) (*pubsub.Client, *pstest.Server) {
	t.Helper()
	ctx := context.Background()
	srv := pstest.NewServer()
	t.Cleanup(func() { _ = srv.Close() })
	conn, err := grpc.NewClient(srv.Addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	client, err := pubsub.NewClient(ctx, "spike", option.WithGRPCConn(conn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	for _, x := range []struct {
		topic, sub string
		ordered    bool
	}{{"settle-log", "auditor", true}, {"records", "stager", false}} {
		topic := "projects/spike/topics/" + x.topic
		if _, err := client.TopicAdminClient.CreateTopic(ctx, &pubsubpb.Topic{Name: topic}); err != nil {
			t.Fatal(err)
		}
		if _, err := client.SubscriptionAdminClient.CreateSubscription(ctx, &pubsubpb.Subscription{
			Name: "projects/spike/subscriptions/" + x.sub, Topic: topic, EnableMessageOrdering: x.ordered,
			AckDeadlineSeconds: 10}); err != nil {
			t.Fatal(err)
		}
	}
	return client, srv
}

// An origin that the front door states is the one the stager gets, and a record
// with none has none: through both sides' own adapters of the record topic.
func TestAnOriginPassesFromTheFrontDoorToTheStager(t *testing.T) {
	ps := pubSub(t)
	records, err := settlelog.OpenRecords(ps, "projects/spike/topics/records", settlelog.Settings{Deadline: time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(records.Stop)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute) // never reached
	defer cancel()
	want := map[string]string{"gwa-edge": "edge", "gwa-none": ""}
	for auth, origin := range want {
		if _, err := frontdoor.FromRecords(records).Publish(auth, settlelog.FullRecord, origin, []byte("body")).Wait(ctx); err != nil {
			t.Fatal(err)
		}
	}
	var mu sync.Mutex
	got := map[string]string{}
	if err := auditor.FromRecordSubscription(settlelog.SubscribeRecords(ps, "projects/spike/subscriptions/stager", -1)).Receive(ctx,
		func(_ context.Context, s auditor.Staged) {
			s.Ack()
			mu.Lock()
			defer mu.Unlock()
			if got[s.Authorization()] = s.Origin(); len(got) == len(want) {
				cancel()
			}
		}); err != nil {
		t.Fatal(err)
	}
	if !maps.Equal(got, want) {
		t.Fatalf("the stager got %v, want %v", got, want)
	}
}

// workspace seeds a workspace with credit, at the trust tier leases need.
func workspace(t *testing.T, credits int64) string {
	t.Helper()
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance",
		map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": credits, "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	return ws
}

// config is a process at ln that runs both roles, on the test's topics.
func config(ln net.Listener) Config {
	cfg := Defaults()
	cfg.Admission, cfg.Auditor = true, true
	cfg.Address, cfg.Listener, cfg.Region, cfg.Key = ln.Addr().String(), ln, "us-central1", key
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
		"projects/spike/subscriptions/stager"
	cfg.Store.RequiredTier = 3
	cfg.CompareRecords = false // its own tests turn it on
	return cfg
}

// start runs a process until stop is called or the test ends, and fails
// the test if it ends with an error.
func start(t *testing.T, cfg Config, c Clients) (stop func()) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- Run(ctx, cfg, c) }()
	var once sync.Once
	stop = func() {
		once.Do(func() {
			cancel()
			select {
			case err := <-done:
				if err != nil {
					t.Errorf("the process ended with %v", err)
				}
			case <-time.After(30 * time.Second):
				t.Error("the process did not stop")
			}
		})
	}
	t.Cleanup(stop)
	return stop
}

// eventually retries f until it reports done, or fails the test after
// within.
func eventually(t *testing.T, within time.Duration, what string, f func() (bool, error)) {
	t.Helper()
	deadline := time.Now().Add(within)
	for {
		done, err := f()
		if err != nil {
			t.Fatalf("%s: %v", what, err)
		}
		if done {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s: not within %v", what, within)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// TestARequestIsAdmittedSettledAndBooked: one process with both roles, its
// gateways' requests over HTTP. An authorize is admitted under a lease its
// owner's top-up was granted; its settle is won, its full record on the
// record topic first; the auditor applies the settle from the settle log and
// commits it as the authorization's winner, charged; and the pending work
// writes its records from the staged full record and marks the pack done.
func TestARequestIsAdmittedSettledAndBooked(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ws := workspace(t, 100_000)
	start(t, config(ln), Clients{Spanner: shared, PubSub: pubSub(t)})

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	var got frontdoor.Authorized
	eventually(t, 20*time.Second, "an admission", func() (bool, error) {
		var err error
		got, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40,
			Boot: []byte("boot")})
		return err == nil && got.Status == frontdoor.Admitted, nil
	})
	e, err := frontdoor.Open(key, got.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: got.Envelope, Charge: 55,
		Full: []byte(`{"request":"r1","boot":"boot","charge":55}`), Money: []byte(`{"cost":55}`)})
	if err != nil || settled.Status != frontdoor.Won || settled.Charge != 55 {
		t.Fatalf("the settle: %+v %v", settled, err)
	}

	s, err := store.New(shared, config(ln).Store)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, 30*time.Second, "the settle booked", func() (bool, error) {
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "settled" && d.Cost.Int64 == 55, err
	})
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	eventually(t, 30*time.Second, "the settle's work done", func() (bool, error) {
		packs, _, err := s.LoadWinners(ctx, ref)
		for _, p := range packs {
			for _, w := range p.Winners {
				if w.AuthorizationID == e.Auth {
					return p.WorkDoneAt.Valid, err
				}
			}
		}
		return false, err
	})
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil || lease.Consumed != 55 {
		t.Fatalf("the lease: %+v %v", lease, err)
	}
}

// TestADeclaredStreamWithNoHeartbeatIsReleased: a stream whose boot declares
// the heartbeat at stream open, admitted through a gateway's authorize and
// sent no heartbeat, is released by its owner once the default
// first-heartbeat allowance and the grace have passed, and not before, as
// the release record's publish time on the settle log shows; and the
// auditor books the release, uncharged.
func TestADeclaredStreamWithNoHeartbeatIsReleased(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ws := workspace(t, 100_000)
	cfg := config(ln)
	// The least grace the store takes with the default publish deadline and
	// skew, and reap rounds every second, so the release comes soon after
	// the default allowance.
	cfg.Store.Grace, cfg.Owner.RenewEvery = 10*time.Second, time.Second
	ps, srv := fakePubSub(t)
	start(t, cfg, Clients{Spanner: shared, PubSub: ps})

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	var got frontdoor.Authorized
	// asked is when the authorize that was admitted was sent: no later than
	// its admission.
	var asked time.Time
	eventually(t, 20*time.Second, "an admission", func() (bool, error) {
		var err error
		asked = time.Now()
		got, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40, Stream: true,
			Boot: []byte("boot"), OpenHeartbeat: true})
		return err == nil && got.Status == frontdoor.Admitted, nil
	})
	e, err := frontdoor.Open(key, got.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, time.Minute, "the release booked", func() (bool, error) {
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "released" && d.Cost.Valid && d.Cost.Int64 == 0, err
	})
	var released []time.Time
	for _, m := range srv.Messages() {
		if r, err := record.Decode(m.Data); err == nil && r.Kind == record.Release && r.Auth == e.Auth {
			released = append(released, m.PublishTime)
		}
	}
	if len(released) != 1 {
		t.Fatalf("%d release records of %s on the settle log", len(released), e.Auth)
	}
	if took, least := released[0].Sub(asked), Defaults().Owner.FirstHeartbeat+cfg.Store.Grace; took < least {
		t.Fatalf("released %v after its admission, before its allowance and the grace, %v", took, least)
	}
}

// TestARequestFindsItsOwnerOnAnotherNode: two admission nodes and an
// auditor member, each a process of its own. A request that comes to one
// node for a workspace whose shard the other owns is admitted by the other's
// owner, over the network, and so is its settle; the auditor books it.
func TestARequestFindsItsOwnerOnAnotherNode(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ps := pubSub(t)
	// The nodes have a database of their own, so their ring holds them
	// alone, not other tests' nodes' rows, live for a while after they stop.
	db, err := emulator.Database(ctx, storetest.UniqueID("route"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	listen := func() net.Listener {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		return ln
	}
	a, b := listen(), listen()
	// A workspace whose one shard the second node owns, of the two.
	var ws string
	for {
		ws = storetest.UniqueID("ws")
		key := ring.ShardKey(ws, 0)
		if ring.Score(b.Addr().String(), key) > ring.Score(a.Addr().String(), key) {
			break
		}
	}
	if _, err := db.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance", map[string]any{
		"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	for _, ln := range []net.Listener{a, b} {
		cfg := config(ln)
		cfg.Auditor = false
		start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	member := config(a)
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	start(t, member, Clients{Spanner: db, PubSub: ps})

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	// Until the first node's view has the second, it owns the shard itself.
	var e frontdoor.Envelope
	eventually(t, 20*time.Second, "an admission by the other node's owner", func() (bool, error) {
		got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40,
			Boot: []byte("boot")})
		if err != nil || got.Status != frontdoor.Admitted {
			return false, nil
		}
		e, err = frontdoor.Open(key, got.Envelope)
		return err == nil && e.Owner == b.Addr().String(), err
	})
	sealed, err := frontdoor.Seal(key, e)
	if err != nil {
		t.Fatal(err)
	}
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: sealed, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || settled.Status != frontdoor.Won || settled.Charge != 30 {
		t.Fatalf("the settle through the other node: %+v %v", settled, err)
	}
	s, err := store.New(db, config(a).Store)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, 30*time.Second, "the settle booked", func() (bool, error) {
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "settled" && d.Cost.Int64 == 30, err
	})
}

// short is a configuration whose leases expire and drain within seconds.
func short(cfg Config) Config {
	cfg.Store.Window, cfg.Store.Skew, cfg.Store.PublishDeadline = 2*time.Second, 200*time.Millisecond,
		500*time.Millisecond
	cfg.Store.MaxLife, cfg.Store.Grace = 3*time.Second, 1500*time.Millisecond
	cfg.Owner.RenewEvery, cfg.Owner.HeartbeatEvery, cfg.Owner.AnswerWait = 500*time.Millisecond, time.Second,
		2*time.Second
	cfg.FrontDoor.OwnerWait = 500 * time.Millisecond
	cfg.Runtime.CommitEvery, cfg.Ticker.Every, cfg.Pending.Every = 200*time.Millisecond, 200*time.Millisecond,
		time.Second
	return cfg
}

// TestAStoppedOwnersLeaseDrains: a request admitted by one node's owner,
// which then stops with no time to hand its leases off, as a killed owner
// does. Its settle, coming to the other node, finds the owner gone and goes
// to the lease's drain log; the lease, no longer renewed,
// expires, and the auditor marks it draining, ticks it, books the drain log
// and closes it once its unlisted holds' life is past; the settle is the
// authorization's winner (spike plan §5, K1).
func TestAStoppedOwnersLeaseDrains(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ps := pubSub(t)
	listen := func() net.Listener {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		return ln
	}
	a, b := listen(), listen()
	var ws string
	for {
		ws = storetest.UniqueID("ws")
		key := ring.ShardKey(ws, 0)
		if ring.Score(b.Addr().String(), key) > ring.Score(a.Addr().String(), key) {
			break
		}
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance", map[string]any{
		"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	stops := map[net.Listener]func(){}
	for _, ln := range []net.Listener{a, b} {
		cfg := short(config(ln))
		cfg.Auditor, cfg.HandOff = false, 0
		stops[ln] = start(t, cfg, Clients{Spanner: shared, PubSub: ps})
	}
	member := short(config(a))
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	start(t, member, Clients{Spanner: shared, PubSub: ps})

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	var got frontdoor.Authorized
	var e frontdoor.Envelope
	eventually(t, 20*time.Second, "an admission by the other node's owner", func() (bool, error) {
		var err error
		got, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40,
			Boot: []byte("boot")})
		if err != nil || got.Status != frontdoor.Admitted {
			return false, nil
		}
		e, err = frontdoor.Open(key, got.Envelope)
		return err == nil && e.Owner == b.Addr().String(), err
	})
	stops[b]()
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: got.Envelope, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || settled.Status != frontdoor.Recorded {
		t.Fatalf("the settle with its owner gone: %+v %v", settled, err)
	}
	s, err := store.New(shared, short(config(a)).Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	eventually(t, 60*time.Second, "the lease closed, its settle booked", func() (bool, error) {
		lease, _, err := s.ReadLease(ctx, ref)
		if err != nil || lease.State != "closed" {
			return false, err
		}
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "settled" && d.Cost.Int64 == 30, err
	})
	// No hand-off listed the lease's holds: it closed by time.
	if lease, _, err := s.ReadLease(ctx, ref); err != nil || lease.HoldsListedSeq.Valid {
		t.Fatalf("the lease of an owner gone with no hand-off: %+v %v", lease, err)
	}
}

// twoNodesWithAuditor starts two admission nodes on db and an auditor member
// on auditorDB, with an optional auditor alert callback onAlert, and returns
// the nodes' listeners, each node's stop, the auditor's stop, and the
// workspace owned by the second node.
func twoNodesWithAuditor(t *testing.T, db, auditorDB *spanner.Client, set func(owner bool, cfg *Config),
	onAlert func(subject, what string)) (a, b net.Listener, stops map[net.Listener]func(), stopAuditor func(), ws string) {
	t.Helper()
	ps := pubSub(t)
	a, b = listen(t), listen(t)
	ws = ownedBy(t, db, b, a, b)
	stops = map[net.Listener]func(){}
	for _, ln := range []net.Listener{a, b} {
		cfg := config(ln)
		cfg.Auditor = false
		if set != nil {
			set(ln == b, &cfg)
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	member := config(a)
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	member.Alert = onAlert
	stopAuditor = start(t, member, Clients{Spanner: auditorDB, PubSub: ps})
	return a, b, stops, stopAuditor, ws
}

// twoNodes starts two admission nodes and an auditor member on a database
// of their own, so that their ring holds them alone, and makes a workspace
// whose one shard the second node owns; set changes each node's
// configuration, told whether it is the shard's owner. It returns the
// nodes' listeners, each node's stop, the database and the workspace.
func twoNodes(t *testing.T, name string, set func(owner bool, cfg *Config)) (a, b net.Listener,
	stops map[net.Listener]func(), db *spanner.Client, ws string) {
	t.Helper()
	dbName := storetest.UniqueID(name)
	var err error
	db, err = emulator.Database(context.Background(), dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	a, b, stops, _, ws = twoNodesWithAuditor(t, db, db, set, nil)
	return a, b, stops, db, ws
}

// memberState is the state the ring's row for the node at ln says.
func memberState(t *testing.T, s *store.Store, ln net.Listener) string {
	t.Helper()
	members, _, err := s.Members(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range members {
		if m.Address == ln.Addr().String() {
			return m.State
		}
	}
	t.Fatalf("no row for %s", ln.Addr())
	return ""
}

// TestAStoppingNodesOwnerHandsItsLeasesOff: a request admitted by one
// node's owner, which is then stopped with time to hand its leases off
// (spike plan K2). The node is marked leaving, and its owner lists the
// lease's open hold in hand-off records and marks the lease draining
// itself, its expiry still ahead; the hold's settle, coming to the other
// node, goes to the drain log; and the auditor stores the listed hold and
// closes the lease once the settle is booked, long before an unknown hold's
// life would have ended.
func TestAStoppingNodesOwnerHandsItsLeasesOff(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	a, b, stops, db, ws := twoNodes(t, "handoff", nil)
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	sealed, e := admitted(t, gw, ws, "r1", b)
	stops[b]()
	s, err := store.New(db, config(a).Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil || lease.State != "draining" || !lease.Expiry.After(time.Now()) {
		t.Fatalf("the lease once its owner stopped: %+v %v", lease, err)
	}
	if state := memberState(t, s, b); state != store.Leaving {
		t.Fatalf("the stopped node's row says %s", state)
	}
	// The auditor installs the hand-off's hold, open, as listed.
	eventually(t, 30*time.Second, "the handed-off hold stored", func() (bool, error) {
		loaded, err := s.Load(ctx, ref)
		if err != nil || !loaded.Lease.HoldsListedSeq.Valid {
			return false, err
		}
		for _, h := range loaded.Holds {
			if h.AuthorizationID == e.Auth {
				return h.Listed && h.Estimate == 40, nil
			}
		}
		return false, nil
	})
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: sealed, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || settled.Status != frontdoor.Recorded {
		t.Fatalf("the settle with its owner gone: %+v %v", settled, err)
	}
	eventually(t, 2*time.Minute, "the listed hold stored, the lease closed, its settle booked", func() (bool, error) {
		lease, _, err := s.ReadLease(ctx, ref)
		if err != nil || lease.State != "closed" || !lease.HoldsListedSeq.Valid {
			return false, err
		}
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "settled" && d.Cost.Int64 == 30, err
	})
}

// TestALeavingNodeKeepsItsLeasesAndTakesNoNew: a stream admitted by one
// node's owner, which heartbeats and is then marked leaving (spike plan
// K3). Its row says so; a new request for the workspace is admitted by the
// other node's owner, and one sent straight to the leaving owner, as by a
// front door whose view is old, is Busy; the stream goes on heartbeating
// through the other node's front door past its lease's expiry when the
// owner left, each heartbeat taken, the lease renewed and open; its settle
// is taken too; and once its hold has ended, the leaving owner's lease
// drains.
func TestALeavingNodeKeepsItsLeasesAndTakesNoNew(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	leave := make(chan struct{})
	a, b, _, db, ws := twoNodes(t, "leaving", func(owner bool, cfg *Config) {
		if owner {
			cfg.Leave = leave
		}
	})
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	var stream frontdoor.Authorized
	eventually(t, 20*time.Second, "a stream admitted by the leaving node's owner", func() (bool, error) {
		var err error
		stream, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40,
			Stream: true, Boot: []byte("boot")})
		if err != nil || stream.Status != frontdoor.Admitted {
			return false, nil
		}
		e, err := frontdoor.Open(key, stream.Envelope)
		return err == nil && e.Owner == b.Addr().String(), err
	})
	beat := func(seq int64, echoed time.Time) time.Time {
		t.Helper()
		hash := sha256.Sum256([]byte(fmt.Sprint("r1/", seq)))
		hb := frontdoor.HeartbeatOf{Envelope: stream.Envelope, GatewaySeq: seq, Hash: hash[:], Echoed: echoed}
		if seq == 1 {
			hb.Basis = []byte("terms")
		}
		got, err := gw.Heartbeat(ctx, hb)
		if err != nil || got.Status != frontdoor.Accepted {
			t.Fatalf("the stream's heartbeat %d: %+v %v", seq, got, err)
		}
		return got.Deadline
	}
	echoed := beat(1, time.Time{})
	e, err := frontdoor.Open(key, stream.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	s, err := store.New(db, config(a).Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	before, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	close(leave)
	eventually(t, 10*time.Second, "the leaving node's row", func() (bool, error) {
		return memberState(t, s, b) == store.Leaving, nil
	})
	admitted(t, gw, ws, "r2", a)
	owners := frontdoor.HTTPOwners{Client: &http.Client{Timeout: 10 * time.Second}, Scheme: "http"}
	got, err := owners.Authorize(ctx, b.Addr().String(), frontdoor.OwnerAuthorize{Workspace: ws, Estimate: 40,
		Boot: []byte("boot")})
	if err != nil || got.Status != frontdoor.Busy {
		t.Fatalf("a request straight to the leaving owner: %+v %v", got, err)
	}
	// The stream outlives the expiry its lease had when its owner left.
	for seq := int64(2); time.Now().Before(before.Expiry.Add(2 * time.Second)); seq++ {
		time.Sleep(3 * time.Second)
		echoed = beat(seq, echoed)
	}
	if lease, _, err := s.ReadLease(ctx, ref); err != nil || lease.State != "open" || !lease.Expiry.After(before.Expiry) {
		t.Fatalf("the leaving owner's lease, its expiry %v when the owner left: %+v %v", before.Expiry, lease, err)
	}
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: stream.Envelope, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || settled.Status != frontdoor.Won {
		t.Fatalf("the stream's settle: %+v %v", settled, err)
	}
	eventually(t, 30*time.Second, "the leaving owner's lease drained", func() (bool, error) {
		lease, _, err := s.ReadLease(ctx, ref)
		return err == nil && lease.State != "open", err
	})
}

// TestTheClockOffsetIsTheOwners: an owner whose clock readings are offset
// (spike plan K6), here an hour back, gives a hold its end of life by its
// offset clock: an hour sooner than a true clock would, more than any
// request's latency.
func TestTheClockOffsetIsTheOwners(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln := listen(t)
	ws := workspace(t, 100_000)
	cfg := config(ln)
	cfg.ClockOffset = -time.Hour
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	var got frontdoor.Authorized
	var asked, answered time.Time
	eventually(t, 20*time.Second, "an admission", func() (bool, error) {
		var err error
		asked = time.Now()
		got, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40,
			Boot: []byte("boot")})
		answered = time.Now()
		return err == nil && got.Status == frontdoor.Admitted, nil
	})
	life := cfg.ClockOffset + cfg.Store.MaxLife
	if lo, hi := asked.Add(life), answered.Add(life); got.EndOfLife.Before(lo) || got.EndOfLife.After(hi) {
		t.Fatalf("an end of life of %v, not between %v and %v", got.EndOfLife, lo, hi)
	}
}

// TestAStartThatBlocksEndsWithItsContext: a process whose start blocks,
// waiting on the parts' context, stops once its own context ends, with no
// leaving, since its parts never started.
func TestAStartThatBlocksEndsWithItsContext(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		left := false
		done := make(chan error, 1)
		finished := make(chan struct{})
		go func() {
			defer close(finished)
			done <- lifecycle(ctx, func(p *parts) {
				p.whenLeaving(func() { left = true })
				<-p.ctx.Done()
				p.startFailed(ctx, p.ctx.Err())
			})
		}()
		defer func() { <-finished }()
		defer cancel()
		time.Sleep(100 * time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the process returned with its start blocked: %v", err)
		default:
		}
		began := time.Now()
		cancel()
		synctest.Wait()
		select {
		case err := <-done:
			if err != nil || left {
				t.Fatalf("a process stopped as its start blocked: %v, left %v", err, left)
			}
		default:
			t.Fatal("the process did not stop")
		}
		if took := time.Since(began); took != 0 {
			t.Fatalf("the process stopped after %v, want 0", took)
		}
	})
}

// TestAProcessLeavesBeforeItsPartsStop: once a process's parts have
// started, its context's end runs what whenLeaving was given, in order,
// while every part still runs, and then stops them; a part's failure stops
// them with no leaving, and is what the process returns.
func TestAProcessLeavesBeforeItsPartsStop(t *testing.T) {
	endsWithinAMinute(t)
	var mu sync.Mutex
	var events []string
	note := func(e string) {
		mu.Lock()
		defer mu.Unlock()
		events = append(events, e)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	started := make(chan *parts, 1)
	go func() {
		done <- lifecycle(ctx, func(p *parts) {
			p.run("part", func(ctx context.Context) error {
				<-ctx.Done()
				note("the part stopped")
				return nil
			})
			p.whenLeaving(func() { note("leaving 1") })
			p.whenLeaving(func() { note("leaving 2") })
			started <- p
		})
	}()
	<-(<-started).armed
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if want := []string{"leaving 1", "leaving 2", "the part stopped"}; !reflect.DeepEqual(events, want) {
		t.Fatalf("the process's stop went %q, want %q", events, want)
	}

	events = nil
	failed := errors.New("failed")
	err := lifecycle(context.Background(), func(p *parts) {
		p.run("part", func(ctx context.Context) error { return failed })
		p.whenLeaving(func() { note("leaving") })
	})
	if !errors.Is(err, failed) || len(events) != 0 {
		t.Fatalf("a failed part: %v, and %q", err, events)
	}

	// A part that fails once the caller has begun the process's leaving
	// ends the leaving at once, and is what the process returns: the
	// leaving it cut short may have left work undone.
	bubble.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		finished := make(chan struct{})
		fail := make(chan struct{})
		leaving := false
		go func() {
			defer close(finished)
			done <- lifecycle(ctx, func(p *parts) {
				p.run("part", func(ctx context.Context) error {
					select {
					case <-fail:
						return failed
					case <-ctx.Done():
						return nil
					}
				})
				p.whenLeaving(func() {
					leaving = true
					<-p.ctx.Done() // the leaving, ended by the failure
				})
			})
		}()
		defer func() { <-finished }()
		failNow := sync.OnceFunc(func() { close(fail) })
		defer failNow()
		defer cancel()
		synctest.Wait()
		cancel()
		time.Sleep(100 * time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the process returned as it left: %v", err)
		default:
		}
		if !leaving {
			t.Fatal("the process did not begin to leave")
		}
		failNow()
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, failed) {
				t.Fatalf("a part that failed as its process left: %v", err)
			}
		default:
			t.Fatal("the leaving did not end at the part's failure")
		}
	})
}

// TestEveryPartAgreesOnTheStoresTimes: the owner, the front door, the
// auditor and the publishers take the times they must agree on from the
// store's configuration.
func TestEveryPartAgreesOnTheStoresTimes(t *testing.T) {
	cfg := Defaults()
	cfg.Store.Window, cfg.Store.Skew, cfg.Store.MaxLife, cfg.Store.Grace = 11*time.Second, 3*time.Second,
		17*time.Minute, 5*time.Minute
	cfg.Store.PublishDeadline = 7 * time.Second
	if d := cfg.publish().Deadline; d != 7*time.Second {
		t.Fatalf("a publish's deadline %v, and the owner's is 7s", d)
	}
	got := cfg.agreed()
	o, f, r := got.Owner, got.FrontDoor, got.Runtime
	if o.Skew != 3*time.Second || o.Window != 11*time.Second || o.Grace != 5*time.Minute ||
		o.HoldLife != 17*time.Minute || f.HoldLife != 17*time.Minute+11*time.Second || r.Skew != 3*time.Second ||
		r.Grace != 5*time.Minute || r.MaxLife != 17*time.Minute {
		t.Fatalf("the owner's %+v, the front door's hold life %v, the auditor's %+v", o, f.HoldLife, r)
	}
}

// TestTheOverdueAllowancesAreTenMinutes: a drain and a pack's pending work
// are told of ten minutes past their time by default, and the defaults
// come through the configuration's setup; zero would tell no one.
func TestTheOverdueAllowancesAreTenMinutes(t *testing.T) {
	cfg := Defaults()
	if cfg.Runtime.DrainOverdue != 10*time.Minute || cfg.Pending.Overdue != 10*time.Minute {
		t.Fatalf("the defaults: a drain's %v, pending work's %v", cfg.Runtime.DrainOverdue, cfg.Pending.Overdue)
	}
	got := cfg.agreed()
	if got.Runtime.DrainOverdue != 10*time.Minute || got.Pending.Overdue != 10*time.Minute {
		t.Fatalf("after the setup: a drain's %v, pending work's %v", got.Runtime.DrainOverdue, got.Pending.Overdue)
	}
}

// TestThePendingWorkIsTwoWorkersDroppingOnceAMinute: the pending sweep
// works two leases' packs at once by default, and drops retired leases'
// staged records at most once a minute, and the defaults come through the
// configuration's setup.
func TestThePendingWorkIsTwoWorkersDroppingOnceAMinute(t *testing.T) {
	for name, cfg := range map[string]Config{"the defaults": Defaults(), "after the setup": Defaults().agreed()} {
		if cfg.Pending.Workers != 2 || cfg.Pending.DropEvery != time.Minute {
			t.Fatalf("%s: %d workers, dropping every %v", name, cfg.Pending.Workers, cfg.Pending.DropEvery)
		}
	}
}

// TestTheFrontDoorAnswersWithinTheControlPlanesBudget: the front door's
// waits compose to an answer within its budget, 1.2 s, which the control
// plane's 1.5 s for a call (fastpath_front_door_timeout_seconds, its
// connection's 0.25 s included; tests/test_fastpath_frontdoor.py holds
// Python to it) outlasts: a settle's publish share, an owner's and a peer's
// full waits and the append's time fit in it, as do an authorize's two
// owners, so no call is cut short but by a publish past its share or a
// scheduler running late. A publish may run past its share to 0.7 s, after
// which an owner keeps more than its own settle log hedge, half its wait,
// and the append its time; and the front door takes these waits.
func TestTheFrontDoorAnswersWithinTheControlPlanesBudget(t *testing.T) {
	fd := Defaults().agreed().FrontDoor
	const controlPlane, connection = 1500 * time.Millisecond, 250 * time.Millisecond
	switch {
	case fd.AnswerWithin <= 0 || fd.AnswerWithin+connection > controlPlane:
		t.Fatalf("an answer budget of %v in the control plane's %v, %v of it the connection's", fd.AnswerWithin,
			controlPlane, connection)
	case fd.AppendWithin <= 0 || fd.PublishWait+fd.OwnerWait+fd.PeerWait+fd.AppendWithin >= fd.AnswerWithin:
		t.Fatalf("a terminal's publish %v, owner %v, peer %v and append %v past the budget %v", fd.PublishWait,
			fd.OwnerWait, fd.PeerWait, fd.AppendWithin, fd.AnswerWithin)
	case 2*fd.OwnerWait > fd.AnswerWithin:
		t.Fatalf("an authorize's two owner waits of %v past the budget %v", fd.OwnerWait, fd.AnswerWithin)
	case fd.PublishMax != 700*time.Millisecond:
		t.Fatalf("a publish's longest wait of %v", fd.PublishMax)
	case fd.AnswerWithin-fd.AppendWithin-fd.PublishMax <= Defaults().SettleHedge ||
		Defaults().SettleHedge*2 != fd.OwnerWait:
		t.Fatalf("an owner left %v after a publish's longest wait, its hedge %v of its wait %v",
			fd.AnswerWithin-fd.AppendWithin-fd.PublishMax, Defaults().SettleHedge, fd.OwnerWait)
	}
	// New reads none of these; it checks the waits.
	fd.Enabled, fd.Owners, fd.Store, fd.Records, fd.Members = func(string) bool { return true }, frontdoor.Direct{},
		struct{ frontdoor.Store }{}, frontdoor.FromRecords(nil), struct{ frontdoor.Members }{}
	fd.Key, fd.Shards = bytes.Repeat([]byte{1}, frontdoor.MinKeySize), func(string) int64 { return 1 }
	if _, err := frontdoor.New(fd); err != nil {
		t.Fatalf("the front door's waits: %v", err)
	}
}

// TestTheFrontDoorLineStatesTheTally: the front door's period line states
// each of its tally's figures, its longest publish in milliseconds, and the
// terminals answered Failed by why.
func TestTheFrontDoorLineStatesTheTally(t *testing.T) {
	got := frontDoorTallyLine(frontdoor.Tally{Published: 90, PublishedLate: 4, PublishMax: 612 * time.Millisecond,
		Short: 2, Failed: frontdoor.Failures{PublishTimeout: 3, PublishError: 1, Gone: 5, Owner: 6, Append: 7,
			Disposition: 8, AdmitEnvelope: 9}})
	want := "fastpath front door: published=90 publish_max_ms=612 published_late=4 calls_short=2 " +
		"failed_publish_timeout=3 failed_publish_error=1 failed_gone=5 failed_owner=6 failed_append=7 " +
		"failed_disposition=8 failed_admit_envelope=9"
	if got != want {
		t.Fatalf("the line:\n%s\nwant\n%s", got, want)
	}
	if got := frontDoorTallyLine(frontdoor.Tally{}); got != "fastpath front door: published=0 publish_max_ms=0 "+
		"published_late=0 calls_short=0 failed_publish_timeout=0 failed_publish_error=0 failed_gone=0 "+
		"failed_owner=0 failed_append=0 failed_disposition=0 failed_admit_envelope=0" {
		t.Fatalf("an empty period's line: %s", got)
	}
}

// lines is a goroutine-safe writer that keeps what was written.
type lines struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *lines) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *lines) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}

// TestAProcessWithNoAlertCallbackWritesJSON: a process given no Alert
// writes each alert as a line of JSON to the default output, standard
// error, with the kind as the label fastpath_alert: a full record of no
// lease's authorization, published to the record topic, is told of so.
func TestAProcessWithNoAlertCallbackWritesJSON(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	out := &lines{}
	saved := alertOutput
	alertOutput = out
	t.Cleanup(func() { alertOutput = saved })
	ps, _ := fakePubSub(t)
	cfg := config(listen(t))
	cfg.Alert = nil
	start(t, cfg, Clients{Spanner: shared, PubSub: ps})
	records, err := settlelog.OpenRecords(ps, cfg.RecordTopic, cfg.publish())
	if err != nil {
		t.Fatal(err)
	}
	defer records.Stop()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := records.Publish("not-an-authorization", settlelog.FullRecord, []byte("x")).Wait(ctx); err != nil {
		t.Fatal(err)
	}
	var line string
	eventually(t, 20*time.Second, "the alert written", func() (bool, error) {
		for _, l := range strings.Split(out.String(), "\n") {
			if strings.Contains(l, "not-an-authorization") {
				line = l
				return true, nil
			}
		}
		return false, nil
	})
	var got map[string]any
	want := map[string]any{
		"message":                       "fastpath alert: " + auditor.AlertNoLeaseAuth,
		"subject":                       "not-an-authorization",
		"logging.googleapis.com/labels": map[string]any{"fastpath_alert": "full_record_of_no_authorization"}}
	body, found := strings.CutPrefix(line, "<3>")
	if !found {
		t.Fatalf("the line without the journal's err priority prefix: %q", line)
	}
	if err := json.Unmarshal([]byte(body), &got); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("the line %q: %v, want %v", line, err, want)
	}
}

// TestANodeWhoseRowIsTakenStops: a node whose ring row another process
// joins under stops, its epoch no longer the row's.
func TestANodeWhoseRowIsTakenStops(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cfg := config(ln)
	cfg.Auditor = false
	run, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- Run(run, cfg, Clients{Spanner: shared, PubSub: pubSub(t)}) }()
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	address := ln.Addr().String()
	eventually(t, 10*time.Second, "the node's row", func() (bool, error) {
		members, _, err := s.Members(ctx)
		for _, m := range members {
			if m.Address == address {
				return true, err
			}
		}
		return false, err
	})
	if _, _, err := s.Join(ctx, address, []string{"owner"}); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "ring row") {
			t.Fatalf("the node stopped with %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the node whose row was taken kept running")
	}
}

// ownedBy is a new workspace, seeded with credit, whose one shard the node
// at by owns among the nodes at among, by rendezvous hashing.
func ownedBy(t *testing.T, db *spanner.Client, by net.Listener, among ...net.Listener) string {
	t.Helper()
	for {
		ws := storetest.UniqueID("ws")
		key, best := ring.ShardKey(ws, 0), true
		for _, ln := range among {
			if ln != by && ring.Score(ln.Addr().String(), key) >= ring.Score(by.Addr().String(), key) {
				best = false
			}
		}
		if !best {
			continue
		}
		if _, err := db.Apply(context.Background(), []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance",
			map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000),
				"trust_tier": int64(3)})}); err != nil {
			t.Fatal(err)
		}
		return ws
	}
}

func listen(t *testing.T) net.Listener {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	return ln
}

// admitted authorizes request through gw until the owner at owner admits
// it, and returns its envelope, sealed and opened.
func admitted(t *testing.T, gw frontdoor.Gateway, ws, request string, owner net.Listener) (string, frontdoor.Envelope) {
	t.Helper()
	var sealed string
	var e frontdoor.Envelope
	eventually(t, 20*time.Second, "an admission by "+owner.Addr().String(), func() (bool, error) {
		got, err := gw.Authorize(context.Background(), frontdoor.AuthorizeOf{Workspace: ws, Request: request,
			Estimate: 40, Boot: []byte("boot")})
		if err != nil || got.Status != frontdoor.Admitted {
			return false, nil
		}
		sealed = got.Envelope
		e, err = frontdoor.Open(key, sealed)
		return err == nil && e.Owner == owner.Addr().String(), err
	})
	return sealed, e
}

// TestALeaseIsRenewedWhileItsOwnerRuns: the owner renews its lease, every
// RenewEvery, a window ahead, so it stays open past its first expiry.
func TestALeaseIsRenewedWhileItsOwnerRuns(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln := listen(t)
	ws := ownedBy(t, shared, ln)
	cfg := short(config(ln))
	cfg.Auditor = false
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	_, e := admitted(t, gw, ws, "r1", ln)
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	first, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	eventually(t, 3*cfg.Store.Window, "the lease renewed past its first expiry", func() (bool, error) {
		l, _, err := s.ReadLease(ctx, ref)
		return err == nil && l.State == "open" && l.Expiry.After(first.Expiry.Add(cfg.Store.Window)), err
	})
}

// TestAnUnreachableOwnersLeaseIsRevoked: three nodes, and a lease whose
// owner stops. Its settles, coming to another node, reach the owner neither
// there nor through the third node, a peer, and go to the drain log; once
// those failures span RevokeAfter, the front door revokes the lease (§4.3).
func TestAnUnreachableOwnersLeaseIsRevoked(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ps := pubSub(t)
	// The three nodes have a database of their own, so their ring holds
	// them alone: the shared one keeps other tests' nodes' rows, live for a
	// while after they stop, which a could pick to relay through.
	db, err := emulator.Database(ctx, storetest.UniqueID("relay"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	// c, the third node, is the peer a sends a terminal through when it
	// cannot reach b: its listener counts the relays it is asked for.
	relays := &sniffed{Listener: listen(t), path: []byte("POST /peer/terminal ")}
	a, b, c := listen(t), listen(t), net.Listener(relays)
	ws := ownedBy(t, db, b, a, b, c)
	stops := map[net.Listener]func(){}
	for _, ln := range []net.Listener{a, b, c} {
		cfg := short(config(ln))
		cfg.Auditor = false
		cfg.FrontDoor.RevokeAfter, cfg.FrontDoor.RevokeEvery = time.Second, 100*time.Millisecond
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	s, err := store.New(db, short(config(a)).Store)
	if err != nil {
		t.Fatal(err)
	}
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	// a's view holds c before b stops: a admits a workspace c owns at c.
	admitted(t, gw, ownedBy(t, db, c, a, b, c), "rc", c)
	first, e := admitted(t, gw, ws, "r1", b)
	second, _ := admitted(t, gw, ws, "r2", b)
	stops[b]()
	for i, sealed := range []string{first, second} {
		if i > 0 {
			time.Sleep(1200 * time.Millisecond)
		}
		got, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: sealed, Charge: 30,
			Full: []byte(`{"charge":30}`), Money: []byte(`{"cost":30}`)})
		if err != nil || got.Status != frontdoor.Recorded {
			t.Fatalf("settle %d with its owner gone: %+v %v", i, got, err)
		}
	}
	// Before a recorded its terminals, it tried b through c, which could not
	// reach b either.
	if n := relays.seen.Load(); n == 0 {
		t.Fatal("a recorded its terminals without asking the third node to relay them")
	}
	eventually(t, 10*time.Second, "the lease revoked", func() (bool, error) {
		l, _, err := s.ReadLease(ctx, store.LeaseRef{Workspace: ws, LeaseID: e.Lease})
		return err == nil && l.Revoked, err
	})
}

// TestPubSubIsTheRegions: the client reaches the region's own endpoint, so
// owners and the auditor's ticks are ordered as one, unless an emulator is
// named.
func TestPubSubIsTheRegions(t *testing.T) {
	t.Setenv("PUBSUB_EMULATOR_HOST", "")
	want := []option.ClientOption{option.WithEndpoint("us-central1-pubsub.googleapis.com:443")}
	if got := PubSubOptions("us-central1"); !reflect.DeepEqual(got, want) {
		t.Fatalf("the options %v", got)
	}
	t.Setenv("PUBSUB_EMULATOR_HOST", "127.0.0.1:8085")
	if got := PubSubOptions("us-central1"); got != nil {
		t.Fatalf("with an emulator, the options %v", got)
	}
}

// TestAProcessStoppedAsItStartsStopsCleanly: a process whose context ends
// before its parts have started returns no error.
func TestAProcessStoppedAsItStartsStopsCleanly(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := Run(ctx, config(listen(t)), Clients{Spanner: shared, PubSub: pubSub(t)}); err != nil {
		t.Fatalf("a process stopped as it started: %v", err)
	}
}

// TestAServerThatFailsFailsTheProcess: a node whose listener fails ends
// the process with that failure, kept though the process's context ends as
// the server closes.
func TestAServerThatFailsFailsTheProcess(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	// The server closes its listener as it returns: the process's context
	// ends then, before the part that runs the server has returned.
	ln := &watchedListener{Listener: listen(t), closed: cancel}
	done := make(chan error, 1)
	go func() { done <- Run(ctx, config(ln), Clients{Spanner: shared, PubSub: pubSub(t)}) }()
	_ = ln.Listener.Close() // the listener fails
	select {
	case err := <-done:
		if !errors.Is(err, net.ErrClosed) {
			t.Fatalf("a process whose listener failed ended with %v", err)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("the process did not stop")
	}
}

// TestASubscriptionThatFailsFailsTheProcess: a subscription that fails,
// the stager's or the auditor's, fails the process as soon as its Receive
// returns, while a callback of it still runs: the node stops serving, and
// the failure is kept though the process's context ends before the
// callback returns.
func TestASubscriptionThatFailsFailsTheProcess(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, c := range []struct {
		sub, alert string
		send       func(t *testing.T, ps *pubsub.Client, cfg Config)
	}{
		{"stager", "no lease's authorization", func(t *testing.T, ps *pubsub.Client, cfg Config) {
			records, err := settlelog.OpenRecords(ps, cfg.RecordTopic, cfg.publish())
			if err != nil {
				t.Fatal(err)
			}
			defer records.Stop()
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if _, err := records.Publish("not-an-authorization", settlelog.FullRecord, []byte("x")).Wait(ctx); err != nil {
				t.Fatal(err)
			}
		}},
		{"auditor", "cannot read", func(t *testing.T, ps *pubsub.Client, cfg Config) {
			log, err := settlelog.OpenLog(ps, cfg.SettleTopic, cfg.publish())
			if err != nil {
				t.Fatal(err)
			}
			defer log.Stop()
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if _, err := log.Publish("no-lease", []byte("not a record"), nil).Wait(ctx); err != nil {
				t.Fatal(err)
			}
		}},
	} {
		t.Run(c.sub, func(t *testing.T) {
			ps, srv := fakePubSub(t)
			// Streams end and open again, so the client finds a deleted
			// subscription gone, which it does not retry.
			srv.SetStreamTimeout(200 * time.Millisecond)
			ln := listen(t)
			cfg := config(ln)
			alerted, release := make(chan struct{}), make(chan struct{})
			letGo := sync.OnceFunc(func() { close(release) })
			t.Cleanup(letGo)
			var once sync.Once
			cfg.Alert = func(subject, what string) {
				if strings.Contains(what, c.alert) {
					once.Do(func() {
						close(alerted)
						<-release
					})
				}
			}
			// The callback held is a part wedged: the failed process exits
			// within its bound all the same, though Run has not returned.
			exited := make(chan int, 1)
			cfg.Exit, cfg.failStop = func(code int) { exited <- code }, 2*time.Second
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan error, 1)
			go func() { done <- Run(ctx, cfg, Clients{Spanner: shared, PubSub: ps}) }()
			c.send(t, ps, cfg)
			select {
			case <-alerted:
			case <-time.After(20 * time.Second):
				t.Fatal("the callback was given nothing")
			}
			if err := ps.SubscriptionAdminClient.DeleteSubscription(context.Background(),
				&pubsubpb.DeleteSubscriptionRequest{Subscription: "projects/spike/subscriptions/" + c.sub}); err != nil {
				t.Fatal(err)
			}
			// Past the client's ten-second shutdown timeout, its Receive
			// returns the failure; the callback still holds.
			eventually(t, 40*time.Second, "the node stopped serving", func() (bool, error) {
				conn, err := net.DialTimeout("tcp", ln.Addr().String(), time.Second)
				if err != nil {
					return true, nil
				}
				_ = conn.Close()
				return false, nil
			})
			select {
			case code := <-exited:
				if code != 1 {
					t.Fatalf("the failed process exited with %d", code)
				}
			case <-time.After(30 * time.Second):
				t.Fatal("the failed process did not exit while its callback held")
			}
			select {
			case err := <-done:
				t.Fatalf("Run returned %v while its callback held", err)
			default:
			}
			cancel()
			letGo()
			select {
			case err := <-done:
				if err == nil || !strings.Contains(err.Error(), "service: "+c.sub) {
					t.Fatalf("a process whose %s subscription failed ended with %v", c.sub, err)
				}
			case <-time.After(30 * time.Second):
				t.Fatal("the process did not stop")
			}
		})
	}
}

// TestANodeThatCannotListenTakesNoRow: a node that cannot listen at its
// address, as when another node serves there, fails before it takes the
// ring's row, so the node that serves keeps its row and runs on. An old
// row at a reused address is not evidence that this process has joined.
func TestANodeThatCannotListenTakesNoRow(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, previous := range []bool{false, true} {
		name := "new-address"
		if previous {
			name = "reused-address"
		}
		t.Run(name, func(t *testing.T) { nodeThatCannotListenTakesNoRow(t, previous) })
	}
}

func nodeThatCannotListenTakesNoRow(t *testing.T, previous bool) {
	t.Helper()
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("listen"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	ln := listen(t)
	cfg := config(ln)
	cfg.Auditor = false
	wantEpoch := int64(1)
	if previous {
		wantEpoch = 42
		old := time.Date(2000, 1, 1, 0, 0, 0, 0, time.UTC)
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_fastpath_member", map[string]any{
			"address": cfg.Address, "epoch": int64(41), "roles": []string{"owner", "frontdoor"},
			"state": store.Leaving, "started_at": old, "heartbeat_at": old,
		})}); err != nil {
			t.Fatal(err)
		}
	}
	ps := pubSub(t)
	run, cancel := context.WithCancel(ctx)
	done := make(chan error, 1)
	go func() {
		done <- Run(run, cfg, Clients{Spanner: db, PubSub: ps})
		close(done)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case err := <-done:
			if err != nil {
				t.Errorf("the process ended with %v", err)
			}
		case <-time.After(30 * time.Second):
			t.Error("the process did not stop")
		}
	})
	s, err := store.New(db, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	address := ln.Addr().String()
	epoch := func() int64 {
		members, _, err := s.Members(ctx)
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range members {
			if m.Address == address {
				return m.Epoch
			}
		}
		return 0
	}
	eventually(t, 10*time.Second, "the current node's row", func() (bool, error) {
		got := epoch()
		// Run starts asynchronously; its predecessor remains observable
		// until this process's Join commits the next epoch atomically.
		if got == 0 || previous && got == wantEpoch-1 {
			return false, nil
		}
		if got != wantEpoch {
			return false, fmt.Errorf("the node's epoch is %d, want %d", got, wantEpoch)
		}
		return true, nil
	})
	serving := epoch()

	second := config(ln)
	second.Auditor, second.Listener = false, nil
	var listenErr *net.OpError
	if err := Run(ctx, second, Clients{Spanner: db, PubSub: pubSub(t)}); !errors.As(err, &listenErr) || listenErr.Op != "listen" {
		t.Fatalf("a second node at the same address did not fail to listen: %v", err)
	}
	if got := epoch(); got != serving {
		t.Fatalf("the row's epoch went from %d to %d", serving, got)
	}
	// The node that serves runs on past a few of its ring rounds.
	select {
	case err := <-done:
		t.Fatalf("the node that serves stopped: %v", err)
	case <-time.After(3 * cfg.Ring):
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

// TestAGivenListenerIsClosed: a listener given to Run is closed however Run
// returns: stopped as it starts, with an owner that cannot start, or with a
// configuration it refuses.
func TestAGivenListenerIsClosed(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	stopped, cancel := context.WithCancel(context.Background())
	cancel()
	for _, c := range []struct {
		name  string
		ctx   context.Context
		set   func(cfg *Config)
		fails bool
	}{
		{"stopped as it starts", stopped, func(*Config) {}, false},
		{"an owner that cannot start", context.Background(), func(cfg *Config) { cfg.Owner.AnswerWait = 0 }, true},
		{"a configuration refused", context.Background(), func(cfg *Config) { cfg.Shards = 0 }, true},
	} {
		closed := make(chan struct{})
		ln := &watchedListener{Listener: listen(t), closed: sync.OnceFunc(func() { close(closed) })}
		cfg := config(ln)
		c.set(&cfg)
		if err := Run(c.ctx, cfg, Clients{Spanner: shared, PubSub: pubSub(t)}); (err != nil) != c.fails {
			t.Fatalf("%s: Run returned %v", c.name, err)
		}
		select {
		case <-closed:
		default:
			t.Fatalf("%s: the listener was left open", c.name)
		}
	}
}

// TestAListenerRunMadeIsClosedOnAFailedStart: a listener Run opened at the
// node's address is closed when a part after it cannot start, so the
// address is free again.
func TestAListenerRunMadeIsClosedOnAFailedStart(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	free := listen(t)
	address := free.Addr().String()
	_ = free.Close()
	cfg := config(free)
	cfg.Listener, cfg.Owner.AnswerWait = nil, 0
	if err := Run(context.Background(), cfg, Clients{Spanner: shared, PubSub: pubSub(t)}); err == nil {
		t.Fatal("a node whose owner cannot start ran")
	}
	ln, err := net.Listen("tcp", address)
	if err != nil {
		t.Fatalf("the address was left taken: %v", err)
	}
	_ = ln.Close()
}

// sniffed is a listener whose connections count the requests they carry
// whose first line begins with path.
type sniffed struct {
	net.Listener
	path []byte
	seen atomic.Int64
}

func (s *sniffed) Accept() (net.Conn, error) {
	c, err := s.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &sniffedConn{Conn: c, s: s}, nil
}

type sniffedConn struct {
	net.Conn
	s *sniffed
	// tail is the last bytes read, shorter than the path, so a path split
	// between two reads is counted once.
	tail []byte
}

func (c *sniffedConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	seen := append(c.tail, b[:n]...)
	c.s.seen.Add(int64(bytes.Count(seen, c.s.path)))
	c.tail = append([]byte(nil), seen[max(0, len(seen)-len(c.s.path)+1):]...)
	return n, err
}

// watchedListener is a listener whose Close calls closed first.
type watchedListener struct {
	net.Listener
	closed func()
}

func (l *watchedListener) Close() error {
	l.closed()
	return l.Listener.Close()
}

// TestAStoppingNodeEndsItsRequests: a request still being read when its
// node stops gets Stopping to finish, then its connection is closed: it is
// not served once the node has stopped.
func TestAStoppingNodeEndsItsRequests(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ln := listen(t)
	cfg := config(ln)
	cfg.Auditor, cfg.Stopping = false, 200*time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- Run(ctx, cfg, Clients{Spanner: shared, PubSub: pubSub(t)}) }()
	var conn net.Conn
	eventually(t, 10*time.Second, "the node serving", func() (bool, error) {
		c, err := net.Dial("tcp", ln.Addr().String())
		if err != nil {
			return false, nil
		}
		conn = c
		return true, nil
	})
	defer conn.Close()
	body := `{"workspace":"ws-1","request":"r1","estimate":40,"boot":"Ym9vdA=="}`
	if _, err := fmt.Fprintf(conn, "POST /v1/authorize HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"+
		"Content-Length: %d\r\n\r\n%s", len(body), body[:10]); err != nil {
		t.Fatal(err)
	}
	time.Sleep(50 * time.Millisecond) // the request being read
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the node did not stop")
	}
	_, _ = conn.Write([]byte(body[10:]))
	_ = conn.SetReadDeadline(time.Now().Add(2 * time.Second))
	answer, _ := io.ReadAll(conn)
	if bytes.Contains(answer, []byte("200 OK")) {
		t.Fatalf("a request was served after its node stopped: %q", answer)
	}
}

// TestAnOwnerCallEndsBeforeItsOwnerStops: a front door's call to its own
// owner can run on after the request that made it has ended; the process
// stops the owner only once that call has returned.
func TestAnOwnerCallEndsBeforeItsOwnerStops(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ln := listen(t)
	ws := ownedBy(t, shared, ln)
	cfg := config(ln)
	cfg.Auditor, cfg.Stopping = false, 100*time.Millisecond
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	cfg.Owner.Overrun = func(e int64) int64 {
		// An admission once its lease is warm: it holds the owner's call.
		once.Do(func() {
			close(entered)
			<-release
		})
		return 0
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- Run(ctx, cfg, Clients{Spanner: shared, PubSub: pubSub(t)}) }()
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	go func() {
		for i := 0; ; i++ {
			select {
			case <-entered:
				return
			default:
			}
			_, _ = gw.Authorize(context.Background(), frontdoor.AuthorizeOf{Workspace: ws, Request: fmt.Sprint(i),
				Estimate: 40, Boot: []byte("boot")})
			time.Sleep(20 * time.Millisecond)
		}
	}()
	select {
	case <-entered:
	case <-time.After(20 * time.Second):
		t.Fatal("no admission reached the owner")
	}
	cancel()
	select {
	case err := <-done:
		t.Fatalf("the process stopped, %v, while its owner's call ran", err)
	case <-time.After(500 * time.Millisecond):
	}
	close(release)
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the process did not stop")
	}
}

// TestTheStagerWaitsForItsCallbacks: the record topic's subscription can end
// with a callback still under way, after its client's shutdown timeout; the
// process stops only once the callback has returned.
func TestTheStagerWaitsForItsCallbacks(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ps := pubSub(t)
	cfg := config(listen(t))
	cfg.Admission, cfg.Address, cfg.Listener = false, storetest.UniqueID("auditor"), nil
	alerted, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	cfg.Alert = func(subject, what string) {
		if strings.Contains(what, "no lease's authorization") {
			once.Do(func() {
				close(alerted)
				<-release
			})
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- Run(ctx, cfg, Clients{Spanner: shared, PubSub: ps}) }()
	records, err := settlelog.OpenRecords(ps, cfg.RecordTopic, cfg.publish())
	if err != nil {
		t.Fatal(err)
	}
	defer records.Stop()
	wctx, wcancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer wcancel()
	// A full record of no lease's authorization: the stager tells of it.
	if _, err := records.Publish("not-an-authorization", settlelog.FullRecord, []byte("x")).Wait(wctx); err != nil {
		t.Fatal(err)
	}
	select {
	case <-alerted:
	case <-time.After(20 * time.Second):
		t.Fatal("the stager was given nothing")
	}
	cancel()
	// Past the client's ten-second shutdown timeout, the callback still
	// holds.
	select {
	case err := <-done:
		t.Fatalf("the process stopped, %v, while the stager's callback ran", err)
	case <-time.After(12 * time.Second):
	}
	close(release)
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the process did not stop")
	}
}

// TestTheSwitchTurnsANodeOffAndOn: a node admits nothing for a workspace
// its switch does not enable, on the gateway's route or the owner's own;
// enabled, it admits on both; turned off, both answer off within the
// switch's bound, three intervals and a read, and stay off; and a request
// admitted before still settles and is booked.
func TestTheSwitchTurnsANodeOffAndOn(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ln := listen(t)
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_credit_balance", map[string]any{
		"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	cfg := short(config(ln))
	// Each read of the switch has an interval to finish; the emulator's can
	// take a few hundred milliseconds.
	cfg.Switch = 500 * time.Millisecond
	cfg.SwitchAttempt = 0 // one read under the shorter budget, as before the attempt bound
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})
	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Timeout: 10 * time.Second}
	gw := frontdoor.Gateway{Client: client, Base: "http://" + ln.Addr().String()}
	direct := frontdoor.HTTPOwners{Client: client, Scheme: "http"}
	authorize := func(request string) (frontdoor.Authorized, frontdoor.OwnerAdmitted) {
		t.Helper()
		got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: request, Estimate: 40,
			Boot: []byte("boot")})
		if err != nil {
			t.Fatal(err)
		}
		owned, err := direct.Authorize(ctx, ln.Addr().String(), frontdoor.OwnerAuthorize{Workspace: ws, Estimate: 40,
			Boot: []byte("boot")})
		if err != nil {
			t.Fatal(err)
		}
		return got, owned
	}
	staysOff := func(when string) {
		t.Helper()
		for until := time.Now().Add(4 * cfg.Switch); time.Now().Before(until); time.Sleep(cfg.Switch / 2) {
			if got, owned := authorize("r-off"); got.Status != frontdoor.Off || owned.Status != frontdoor.Off {
				t.Fatalf("%s: the gateway's route %+v, the owner's %+v", when, got, owned)
			}
		}
	}
	staysOff("never enabled")

	if _, _, err := s.SetWorkspace(ctx, ws, true, store.Reason{}); err != nil {
		t.Fatal(err)
	}
	var admitted frontdoor.Authorized
	var owned frontdoor.OwnerAdmitted
	eventually(t, 20*time.Second, "admitted on both routes", func() (bool, error) {
		if admitted.Status != frontdoor.Admitted || owned.Status != frontdoor.Admitted {
			a, o := authorize("r1")
			if admitted.Status != frontdoor.Admitted {
				admitted = a
			}
			if owned.Status != frontdoor.Admitted {
				owned = o
			}
		}
		return admitted.Status == frontdoor.Admitted && owned.Status == frontdoor.Admitted, nil
	})
	e, err := frontdoor.Open(key, admitted.Envelope)
	if err != nil {
		t.Fatal(err)
	}

	if _, _, err := s.SetWorkspace(ctx, ws, false, store.Reason{Kind: store.HoldOperator}); err != nil {
		t.Fatal(err)
	}
	off := time.Now()
	eventually(t, 10*time.Second, "off on both routes", func() (bool, error) {
		got, o := authorize("r2")
		return got.Status == frontdoor.Off && o.Status == frontdoor.Off, nil
	})
	if took := time.Since(off); took > 3*cfg.Switch+2*time.Second {
		t.Fatalf("off on both routes %v after the switch turned off", took)
	}
	staysOff("turned off")

	if refunded, err := gw.Refund(ctx, frontdoor.RefundOf{Envelope: owned.Envelope, Money: []byte(`{"cost":0}`)}); err != nil ||
		(refunded.Status != frontdoor.Won && refunded.Status != frontdoor.Recorded) {
		t.Fatalf("the owner's route's request refunded after the switch turned off: %+v %v", refunded, err)
	}
	settled, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: admitted.Envelope, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || (settled.Status != frontdoor.Won && settled.Status != frontdoor.Recorded) {
		t.Fatalf("a request admitted before the switch turned off, settled after: %+v %v", settled, err)
	}
	eventually(t, 60*time.Second, "the settle booked", func() (bool, error) {
		d, err := s.Disposition(ctx, e.Auth)
		return err == nil && d.Outcome == "settled" && d.Cost.Int64 == 30, err
	})
}

// TestARotationsPhasesTakeEachOthersEnvelopes: in a key rotation's deploy,
// a node of the second phase, sealing with the new key and accepting the
// old, settles a request that a node of the first phase admitted, its owner
// sealing the envelope with the old key while accepting the new.
func TestARotationsPhasesTakeEachOthersEnvelopes(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	rotated := bytes.Repeat([]byte{9}, frontdoor.MinKeySize)
	a, b, _, _, ws := twoNodes(t, "rotation", func(owner bool, cfg *Config) {
		if owner {
			cfg.AcceptKeys = [][]byte{rotated}
		} else {
			cfg.Key, cfg.AcceptKeys = rotated, [][]byte{key}
		}
	})
	client := &http.Client{Timeout: 10 * time.Second}
	sealed, _ := admitted(t, frontdoor.Gateway{Client: client, Base: "http://" + b.Addr().String()}, ws, "r1", b)
	second := frontdoor.Gateway{Client: client, Base: "http://" + a.Addr().String()}
	settled, err := second.Settle(ctx, frontdoor.SettleOf{Envelope: sealed, Charge: 30,
		Full: []byte(`{"request":"r1","boot":"boot","charge":30}`), Money: []byte(`{"cost":30}`)})
	if err != nil || settled.Status != frontdoor.Won || settled.Charge != 30 {
		t.Fatalf("the first phase's request settled through the second's node: %+v %v", settled, err)
	}
}

// TestAMemberRowSaysWhatAProcessRuns: an admission node that runs an
// auditor member too is a member with every role, and an auditor member of
// its own, with no listener, is a member live with the auditor role alone,
// so a deploy sees what each process runs. Before a restarted process's
// Join commits, readers may still see its predecessor at the old epoch.
func TestAMemberRowSaysWhatAProcessRuns(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, previous := range []bool{false, true} {
		name := "new-address"
		if previous {
			name = "reused-address"
		}
		t.Run(name, func(t *testing.T) { memberRowSaysWhatAProcessRuns(t, previous) })
	}
}

func memberRowSaysWhatAProcessRuns(t *testing.T, previous bool) {
	t.Helper()
	const previousEpoch = int64(41)
	previousRoles := []string{"owner", "frontdoor"}
	ctx := context.Background()
	// A database per case keeps unrelated members out; the reused case
	// deliberately leaves the predecessor's row at the same address.
	db, err := emulator.Database(ctx, storetest.UniqueID("member"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	ln := listen(t)
	both := config(ln)
	alone := config(ln)
	alone.Admission, alone.Address, alone.Listener = false, storetest.UniqueID("auditor"), nil
	if previous {
		old := time.Date(2000, 1, 1, 0, 0, 0, 0, time.UTC)
		for _, address := range []string{both.Address, alone.Address} {
			if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_fastpath_member", map[string]any{
				"address": address, "epoch": previousEpoch, "roles": previousRoles,
				"state": store.Leaving, "started_at": old, "heartbeat_at": old,
			})}); err != nil {
				t.Fatal(err)
			}
		}
	}
	ps := pubSub(t)
	s, err := store.New(db, both.Store)
	if err != nil {
		t.Fatal(err)
	}
	wantEpoch := int64(1)
	if previous {
		wantEpoch = previousEpoch + 1
		for _, address := range []string{both.Address, alone.Address} {
			st, err := s.NodeStatus(ctx, address)
			if err != nil || !st.Found || st.Epoch != previousEpoch || st.State != store.Leaving || st.Live ||
				!slices.Equal(st.Roles, previousRoles) {
				t.Fatalf("the predecessor: %+v, %v", st, err)
			}
		}
	}
	start(t, both, Clients{Spanner: db, PubSub: ps})
	start(t, alone, Clients{Spanner: db, PubSub: ps})
	for _, c := range []struct {
		address string
		roles   []string
	}{{both.Address, []string{"owner", "frontdoor", "auditor"}}, {alone.Address, []string{"auditor"}}} {
		eventually(t, 10*time.Second, "the member row of "+c.address, func() (bool, error) {
			st, err := s.NodeStatus(ctx, c.address)
			if err != nil || !st.Found {
				return false, err
			}
			// start launches Run asynchronously. Join replaces the old
			// incarnation atomically, not when the goroutine is launched.
			if previous && st.Epoch == wantEpoch-1 {
				if st.State != store.Leaving || st.Live || !slices.Equal(st.Roles, previousRoles) {
					return false, fmt.Errorf("the predecessor changed before Join: %+v", st)
				}
				return false, nil
			}
			if st.Epoch != wantEpoch || !slices.Equal(st.Roles, c.roles) || st.State != store.Serving {
				return false, fmt.Errorf("the row: %+v", st)
			}
			return st.Live, nil
		})
	}
}

// TestAnAlertIsALineOfJSON: the default alert is one line of JSON for
// Cloud Logging: severity ERROR, the message, the subject, and the alert's
// kind as the label fastpath_alert, "other" for a message of no kind.
func TestAnAlertIsALineOfJSON(t *testing.T) {
	var out bytes.Buffer
	writeAlert(&out, "lease-1", auditor.AlertGap)
	writeAlert(&out, "gwa-2", "something new")
	lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if len(lines) != 2 {
		t.Fatalf("the lines: %q", out.String())
	}
	for i, want := range []map[string]any{
		{"message": "fastpath alert: " + auditor.AlertGap, "subject": "lease-1",
			"logging.googleapis.com/labels": map[string]any{"fastpath_alert": "gap"}},
		{"message": "fastpath alert: something new", "subject": "gwa-2",
			"logging.googleapis.com/labels": map[string]any{"fastpath_alert": "other"}},
	} {
		// The journal's err priority prefixes the JSON; systemd strips it.
		body, found := strings.CutPrefix(lines[i], "<3>")
		if !found {
			t.Fatalf("line %d without the priority prefix: %q", i, lines[i])
		}
		var got map[string]any
		if err := json.Unmarshal([]byte(body), &got); err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("line %d: %q: %v, want %v", i, lines[i], err, want)
		}
	}
}

// TestAFailedProcessExitsThoughAPartIsWedged: a part's failure, the
// auditor's stalled commits here, exits the process with code 1 within
// FailStop though another part is wedged in a call that does not heed its
// context, so that systemd starts the unit again.
func TestAFailedProcessExitsThoughAPartIsWedged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		wedge := make(chan struct{})
		openWedge := sync.OnceFunc(func() { close(wedge) })
		exited := make(chan int, 2)
		done := make(chan error, 1)
		finished := make(chan struct{})
		began := time.Now()
		go func() {
			defer close(finished)
			done <- lifecycle(context.Background(), func(p *parts) {
				p.exit, p.failStop = func(code int) { exited <- code }, 100*time.Millisecond
				p.run("pending work", func(context.Context) error {
					<-wedge // as a call that does not heed its context
					return nil
				})
				p.run("auditor", func(context.Context) error { return auditor.ErrCommitStalled })
			})
		}()
		defer func() { <-finished }()
		defer openWedge()
		time.Sleep(100*time.Millisecond - 1)
		synctest.Wait()
		select {
		case code := <-exited:
			t.Fatalf("exited early with %d after %v, want 100ms", code, time.Since(began))
		default:
		}
		time.Sleep(1)
		synctest.Wait()
		select {
		case code := <-exited:
			if code != 1 || time.Since(began) != 100*time.Millisecond {
				t.Fatalf("exited with %d after %v, want 1 after 100ms", code, time.Since(began))
			}
		default:
			t.Fatal("the failed process did not exit")
		}
		time.Sleep(200 * time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the parts stopped though one is wedged: %v", err)
		default:
		}
		beganDone := time.Now()
		openWedge()
		synctest.Wait()
		select {
		case <-done:
		default:
			t.Fatal("the parts did not stop after wedge released")
		}
		if took := time.Since(beganDone); took != 0 {
			t.Fatalf("the parts stopped %v after wedge released, want 0", took)
		}
		// Past the servers' wait for their requests, and the 5 s at most that
		// the edge's own work takes to end after it.
		if d := Defaults(); FailStop < d.Stopping+5*time.Second {
			t.Fatalf("FailStop is %v, Stopping %v", FailStop, d.Stopping)
		}
	})
}

// TestWriteAlertNewKindsAndServiceFilterPredicates checks the real emitted
// output for the service-owned canary filter predicates: writeAlert's
// labels.fastpath_alert for all four new PR 0 alert kinds (parsed after
// stripping "<3>" and lifting logging.googleapis.com/labels), auditorTallyLine's
// "fastpath auditor: window_end=" prefix, and parts.fail's failStop timer line
// "service: the process had not stopped".
func TestWriteAlertNewKindsAndServiceFilterPredicates(t *testing.T) {
	cases := []struct {
		subject  string
		what     string
		wantKind string
	}{
		{"lease-big", auditor.AlertCommitTooLarge, "commit_too_large"},
		{"lease=lease-1 committed=1 estimated=38 actual=40", auditor.AlertCommitMutationUnderestimate, "commit_mutation_underestimate"},
		{"lease=lease-q code=InvalidArgument", auditor.AlertLeaseQuarantined, "lease_quarantined"},
		{"lease=lease-cell code=pack_cell_limit", auditor.AlertLeaseQuarantined, "lease_quarantined"},
		{"periods=3 classes=Unavailable:3", auditor.AlertCommitFailuresRepeated, "commit_failures_repeated"},
	}
	var out bytes.Buffer
	for _, tc := range cases {
		writeAlert(&out, tc.subject, tc.what)
	}
	rawLines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if len(rawLines) != len(cases) {
		t.Fatalf("wrote %d lines, want %d: %q", len(rawLines), len(cases), out.String())
	}
	for i, tc := range cases {
		labels, subject, message, err := parseAlertLine(rawLines[i])
		if err != nil {
			t.Fatalf("line %d: %v", i, err)
		}
		if labels["fastpath_alert"] != tc.wantKind {
			t.Fatalf("line %d labels.fastpath_alert = %q, want %q", i, labels["fastpath_alert"], tc.wantKind)
		}
		if subject != tc.subject || message != "fastpath alert: "+tc.what {
			t.Fatalf("line %d got subject=%q message=%q", i, subject, message)
		}
	}

	tallyOut := auditorTallyLine(auditor.Tally{
		WindowEnd:     time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC),
		PeriodSeconds: 60,
	})
	if !strings.Contains(tallyOut, "fastpath auditor: window_end=") {
		t.Fatalf("auditorTallyLine missing filter predicate: %q", tallyOut)
	}

	logBuf := &lines{}
	saved := log.Writer()
	log.SetOutput(logBuf)
	t.Cleanup(func() { log.SetOutput(saved) })
	bubble.Test(t, func(t *testing.T) {
		wedge := make(chan struct{})
		openWedge := sync.OnceFunc(func() { close(wedge) })
		exited := make(chan int, 2)
		done := make(chan error, 1)
		finished := make(chan struct{})
		began := time.Now()
		go func() {
			defer close(finished)
			done <- lifecycle(context.Background(), func(p *parts) {
				p.exit, p.failStop = func(code int) { exited <- code }, 50*time.Millisecond
				p.run("pending work", func(context.Context) error {
					<-wedge
					return nil
				})
				p.run("auditor", func(context.Context) error { return auditor.ErrCommitStalled })
			})
		}()
		defer func() { <-finished }()
		defer openWedge()
		time.Sleep(50*time.Millisecond - 1)
		synctest.Wait()
		select {
		case code := <-exited:
			t.Fatalf("failStop fired early with %d after %v, want 50ms", code, time.Since(began))
		default:
		}
		time.Sleep(1)
		synctest.Wait()
		select {
		case code := <-exited:
			if code != 1 || time.Since(began) != 50*time.Millisecond {
				t.Fatalf("exit code = %d after %v, want 1 after 50ms", code, time.Since(began))
			}
		default:
			t.Fatal("failStop timer did not call exit")
		}
		if !strings.Contains(logBuf.String(), "service: the process had not stopped") {
			t.Fatalf("failStop log missing predicate: %q", logBuf.String())
		}
		beganDone := time.Now()
		openWedge()
		synctest.Wait()
		select {
		case <-done:
		default:
			t.Fatal("lifecycle did not exit after wedge released")
		}
		if took := time.Since(beganDone); took != 0 {
			t.Fatalf("lifecycle exited %v after wedge released, want 0", took)
		}
	})
}

type txIDKey struct {
	session string
	id      string
}

type capturedTx struct {
	session          string
	id               []byte
	txTag            string
	explicitBegin    bool
	reads            []*sppb.ReadRequest
	streamSQLs       []*sppb.ExecuteSqlRequest
	sqls             []*sppb.ExecuteSqlRequest
	initialMutations []*sppb.Mutation
	commitReq        *sppb.CommitRequest
	commitResp       *sppb.CommitResponse
	committed        bool
	commitTS         time.Time
}

type auditorTxTracker struct {
	mu      sync.Mutex
	txs     map[txIDKey]*capturedTx
	changed chan struct{}
	onWait  func()
}

func newAuditorTxTracker() *auditorTxTracker {
	return &auditorTxTracker{
		txs:     map[txIDKey]*capturedTx{},
		changed: make(chan struct{}),
	}
}

func (tr *auditorTxTracker) txLocked(session string, id []byte) *capturedTx {
	k := txIDKey{session: session, id: string(id)}
	tx := tr.txs[k]
	if tx == nil {
		tx = &capturedTx{session: session, id: slices.Clone(id)}
		tr.txs[k] = tx
	}
	return tx
}

func (tr *auditorTxTracker) broadcastLocked() {
	close(tr.changed)
	tr.changed = make(chan struct{})
}

func (tr *auditorTxTracker) unary(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
	invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
	err := invoker(ctx, method, req, reply, cc, opts...)
	switch r := req.(type) {
	case *sppb.BeginTransactionRequest:
		if err == nil {
			if txMsg, ok := reply.(*sppb.Transaction); ok && len(txMsg.GetId()) > 0 {
				tr.mu.Lock()
				tx := tr.txLocked(r.GetSession(), txMsg.GetId())
				tx.explicitBegin = true
				tr.mu.Unlock()
			}
		}
	case *sppb.ExecuteSqlRequest:
		if err == nil {
			id := r.GetTransaction().GetId()
			if len(id) == 0 {
				if rs, ok := reply.(*sppb.ResultSet); ok {
					id = rs.GetMetadata().GetTransaction().GetId()
				}
			}
			if len(id) > 0 {
				cloned := proto.Clone(r).(*sppb.ExecuteSqlRequest)
				tr.mu.Lock()
				tx := tr.txLocked(r.GetSession(), id)
				tx.sqls = append(tx.sqls, cloned)
				tr.mu.Unlock()
			}
		}
	case *sppb.CommitRequest:
		if id := r.GetTransactionId(); len(id) > 0 {
			clonedReq := proto.Clone(r).(*sppb.CommitRequest)
			tr.mu.Lock()
			tx := tr.txLocked(r.GetSession(), id)
			if len(clonedReq.Mutations) > 0 && len(tx.initialMutations) == 0 {
				tx.initialMutations = make([]*sppb.Mutation, len(clonedReq.Mutations))
				for i, m := range clonedReq.Mutations {
					tx.initialMutations[i] = proto.Clone(m).(*sppb.Mutation)
				}
			} else if len(clonedReq.Mutations) == 0 && len(tx.initialMutations) > 0 {
				clonedReq.Mutations = make([]*sppb.Mutation, len(tx.initialMutations))
				for i, m := range tx.initialMutations {
					clonedReq.Mutations[i] = proto.Clone(m).(*sppb.Mutation)
				}
			}
			tx.commitReq = clonedReq
			tx.txTag = clonedReq.GetRequestOptions().GetTransactionTag()
			if err == nil {
				if resp, ok := reply.(*sppb.CommitResponse); ok && resp.GetMultiplexedSessionRetry() == nil {
					if ts := resp.GetCommitTimestamp(); ts != nil && !ts.AsTime().IsZero() {
						tx.committed = true
						tx.commitTS = ts.AsTime().UTC()
						tx.commitResp = proto.Clone(resp).(*sppb.CommitResponse)
					}
				}
			}
			tr.broadcastLocked()
			tr.mu.Unlock()
		}
	}
	return err
}

func (tr *auditorTxTracker) stream(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
	streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
	cs, err := streamer(ctx, desc, cc, method, opts...)
	if err != nil {
		return nil, err
	}
	return &trackedClientStream{ClientStream: cs, tracker: tr}, nil
}

type trackedClientStream struct {
	grpc.ClientStream
	tracker *auditorTxTracker

	mu          sync.Mutex
	session     string
	pendingRead *sppb.ReadRequest
	pendingSQL  *sppb.ExecuteSqlRequest
	attached    bool
}

func (s *trackedClientStream) SendMsg(m any) error {
	if err := s.ClientStream.SendMsg(m); err != nil {
		return err
	}
	switch r := m.(type) {
	case *sppb.ReadRequest:
		cloned := proto.Clone(r).(*sppb.ReadRequest)
		if id := cloned.GetTransaction().GetId(); len(id) > 0 {
			s.tracker.mu.Lock()
			tx := s.tracker.txLocked(cloned.GetSession(), id)
			tx.reads = append(tx.reads, cloned)
			s.tracker.mu.Unlock()
			s.mu.Lock()
			s.attached = true
			s.mu.Unlock()
		} else {
			s.mu.Lock()
			s.session = cloned.GetSession()
			s.pendingRead = cloned
			s.mu.Unlock()
		}
	case *sppb.ExecuteSqlRequest:
		cloned := proto.Clone(r).(*sppb.ExecuteSqlRequest)
		if id := cloned.GetTransaction().GetId(); len(id) > 0 {
			s.tracker.mu.Lock()
			tx := s.tracker.txLocked(cloned.GetSession(), id)
			tx.streamSQLs = append(tx.streamSQLs, cloned)
			s.tracker.mu.Unlock()
			s.mu.Lock()
			s.attached = true
			s.mu.Unlock()
		} else {
			s.mu.Lock()
			s.session = cloned.GetSession()
			s.pendingSQL = cloned
			s.mu.Unlock()
		}
	}
	return nil
}

func (s *trackedClientStream) RecvMsg(m any) error {
	if err := s.ClientStream.RecvMsg(m); err != nil {
		return err
	}
	s.mu.Lock()
	if s.attached {
		s.mu.Unlock()
		return nil
	}
	if prs, ok := m.(*sppb.PartialResultSet); ok {
		if id := prs.GetMetadata().GetTransaction().GetId(); len(id) > 0 {
			sess := s.session
			pr, ps := s.pendingRead, s.pendingSQL
			s.pendingRead, s.pendingSQL, s.attached = nil, nil, true
			s.mu.Unlock()
			if pr != nil || ps != nil {
				s.tracker.mu.Lock()
				tx := s.tracker.txLocked(sess, id)
				if pr != nil {
					tx.reads = append(tx.reads, pr)
				}
				if ps != nil {
					tx.streamSQLs = append(tx.streamSQLs, ps)
				}
				s.tracker.mu.Unlock()
			}
			return nil
		}
	}
	s.mu.Unlock()
	return nil
}

func cloneCapturedTx(tx *capturedTx) capturedTx {
	out := capturedTx{
		session:       tx.session,
		id:            slices.Clone(tx.id),
		txTag:         tx.txTag,
		explicitBegin: tx.explicitBegin,
		committed:     tx.committed,
		commitTS:      tx.commitTS,
	}
	for _, r := range tx.reads {
		out.reads = append(out.reads, proto.Clone(r).(*sppb.ReadRequest))
	}
	for _, r := range tx.streamSQLs {
		out.streamSQLs = append(out.streamSQLs, proto.Clone(r).(*sppb.ExecuteSqlRequest))
	}
	for _, r := range tx.sqls {
		out.sqls = append(out.sqls, proto.Clone(r).(*sppb.ExecuteSqlRequest))
	}
	if tx.commitReq != nil {
		out.commitReq = proto.Clone(tx.commitReq).(*sppb.CommitRequest)
	}
	if tx.commitResp != nil {
		out.commitResp = proto.Clone(tx.commitResp).(*sppb.CommitResponse)
	}
	return out
}

func isSQLUpdateOf(sql, table string) bool {
	fields := strings.Fields(sql)
	if len(fields) < 2 || !strings.EqualFold(fields[0], "UPDATE") {
		return false
	}
	target := strings.Trim(fields[1], "`")
	return strings.EqualFold(target, table)
}

func sqlParamString(req *sppb.ExecuteSqlRequest, name string) (string, bool) {
	if req == nil || req.GetParams() == nil {
		return "", false
	}
	v, ok := req.GetParams().GetFields()[name]
	if !ok || v == nil {
		return "", false
	}
	sv, ok := v.GetKind().(*structpb.Value_StringValue)
	if !ok {
		return "", false
	}
	return sv.StringValue, true
}

func sqlParamInt64(req *sppb.ExecuteSqlRequest, name string) (int64, bool) {
	s, ok := sqlParamString(req, name)
	if !ok {
		return 0, false
	}
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return 0, false
	}
	return n, true
}

func txMatchesManifest(tx *capturedTx, ref store.LeaseRef, listedSeq int64) bool {
	if !tx.committed || tx.txTag != "fastpath-commit-v2" {
		return false
	}
	for _, req := range tx.streamSQLs {
		if !isSQLUpdateOf(req.GetSql(), "tr_lease") {
			continue
		}
		w, wok := sqlParamString(req, "w")
		l, lok := sqlParamString(req, "l")
		listed, ok := sqlParamInt64(req, "listed")
		if wok && lok && ok && w == ref.Workspace && l == ref.LeaseID && listed == listedSeq {
			return true
		}
	}
	return false
}

// waitForManifest waits until a final successful fastpath-commit-v2 Commit
// response is recorded for the manifest transaction, checking existing state
// under tr.mu before blocking so an already-received response is never missed.
func (tr *auditorTxTracker) waitForManifest(ctx context.Context, ref store.LeaseRef, listedSeq int64) (capturedTx, error) {
	for {
		tr.mu.Lock()
		for _, tx := range tr.txs {
			if txMatchesManifest(tx, ref, listedSeq) {
				out := cloneCapturedTx(tx)
				tr.mu.Unlock()
				return out, nil
			}
		}
		ch := tr.changed
		onWait := tr.onWait
		tr.mu.Unlock()
		if onWait != nil {
			onWait()
		}
		select {
		case <-ch:
		case <-ctx.Done():
			return capturedTx{}, ctx.Err()
		}
	}
}

func (tr *auditorTxTracker) committedFastpathTxs() []capturedTx {
	tr.mu.Lock()
	defer tr.mu.Unlock()
	var out []capturedTx
	for _, tx := range tr.txs {
		if tx.committed && tx.txTag == "fastpath-commit-v2" {
			out = append(out, cloneCapturedTx(tx))
		}
	}
	slices.SortFunc(out, func(a, b capturedTx) int {
		if c := a.commitTS.Compare(b.commitTS); c != 0 {
			return c
		}
		return strings.Compare(string(a.id), string(b.id))
	})
	return out
}

type reconstructedLease struct {
	req       store.CommitRequest
	packBytes int
	hasPack   bool
}

var expectedFaultFreeLeaseSetCols = []string{
	"commit_version",
	"applied_seq",
	"last_tick",
	"audit_osum",
	"allocation",
	"consumed",
	"shortfall_total",
	"returned",
	"fault_usage",
	"boundary_seq",
	"boundary_publish_time",
	"holds_listed_seq",
	"audit_fault_seq",
}

var expectedRevokedLeaseSetCols = append(slices.Clone(expectedFaultFreeLeaseSetCols), "revoked")

// parseUpdateSetColumns parses the top-level "col = expr" assignment targets
// between SET and WHERE (or THEN RETURN) in a captured UPDATE statement.
func parseUpdateSetColumns(sql string) ([]string, error) {
	upper := strings.ToUpper(sql)
	findKeyword := func(from int, kw string) int {
		isIdent := func(b byte) bool {
			return (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9') || b == '_'
		}
		depth := 0
		inQuote := false
		for i := from; i <= len(upper)-len(kw); i++ {
			ch := upper[i]
			if inQuote {
				if ch == '\'' {
					if i+1 < len(upper) && upper[i+1] == '\'' {
						i++
						continue
					}
					inQuote = false
				}
				continue
			}
			switch ch {
			case '\'':
				inQuote = true
			case '(':
				depth++
			case ')':
				depth--
			}
			if depth == 0 && strings.HasPrefix(upper[i:], kw) {
				beforeOK := i == 0 || !isIdent(upper[i-1])
				afterOK := i+len(kw) == len(upper) || !isIdent(upper[i+len(kw)])
				if beforeOK && afterOK {
					return i
				}
			}
		}
		return -1
	}
	setIdx := findKeyword(0, "SET")
	if setIdx < 0 {
		return nil, fmt.Errorf("UPDATE missing SET clause: %s", sql)
	}
	bodyStart := setIdx + len("SET")
	bodyEnd := findKeyword(bodyStart, "WHERE")
	if thenIdx := findKeyword(bodyStart, "THEN"); thenIdx >= 0 && (bodyEnd < 0 || thenIdx < bodyEnd) {
		bodyEnd = thenIdx
	}
	if bodyEnd < 0 {
		return nil, fmt.Errorf("UPDATE missing WHERE/THEN terminator: %s", sql)
	}
	body := sql[bodyStart:bodyEnd]
	var parts []string
	depth := 0
	inQuote := false
	segStart := 0
	for i := 0; i < len(body); i++ {
		ch := body[i]
		if inQuote {
			if ch == '\'' {
				if i+1 < len(body) && body[i+1] == '\'' {
					i++
					continue
				}
				inQuote = false
			}
			continue
		}
		switch ch {
		case '\'':
			inQuote = true
		case '(':
			depth++
		case ')':
			depth--
		case ',':
			if depth == 0 {
				parts = append(parts, body[segStart:i])
				segStart = i + 1
			}
		}
	}
	if depth != 0 || inQuote {
		return nil, fmt.Errorf("unbalanced SET clause: %s", sql)
	}
	parts = append(parts, body[segStart:])
	cols := make([]string, 0, len(parts))
	seen := make(map[string]bool, len(parts))
	for _, p := range parts {
		lhs, _, ok := strings.Cut(p, "=")
		if !ok {
			return nil, fmt.Errorf("malformed SET assignment %q", strings.TrimSpace(p))
		}
		col := strings.ToLower(strings.Trim(strings.TrimSpace(lhs), "`"))
		if col == "" || strings.ContainsAny(col, " \t\r\n") {
			return nil, fmt.Errorf("invalid SET column %q", col)
		}
		if seen[col] {
			return nil, fmt.Errorf("duplicate SET column %q", col)
		}
		seen[col] = true
		cols = append(cols, col)
	}
	return cols, nil
}

type reconstructedTx struct {
	leases              map[store.LeaseRef]*reconstructedLease
	leaseUpdates        int
	revokedLeaseUpdates int
	leaseSetCols        [][]string
	donorUpdates        int
	creditUpdates       int
	holdUpserts         int
	badHoldColCount     int
	unlistedHoldUpserts int
	holdAuths           map[string]bool
	holdDeletes         int
	winnerInserts       int
	winnerCount         int
	dropChunkDeletes    int
	chunkUpserts        int
	estMut              int
	estBytes            int
}

func rowString(cols map[string]int, row *structpb.ListValue, name string) (string, error) {
	idx, ok := cols[name]
	if !ok || idx >= len(row.GetValues()) {
		return "", fmt.Errorf("missing column %q", name)
	}
	sv, ok := row.GetValues()[idx].GetKind().(*structpb.Value_StringValue)
	if !ok {
		return "", fmt.Errorf("column %q is not string", name)
	}
	return sv.StringValue, nil
}

func rowBool(cols map[string]int, row *structpb.ListValue, name string) (bool, error) {
	idx, ok := cols[name]
	if !ok || idx >= len(row.GetValues()) {
		return false, fmt.Errorf("missing column %q", name)
	}
	bv, ok := row.GetValues()[idx].GetKind().(*structpb.Value_BoolValue)
	if !ok {
		return false, fmt.Errorf("column %q is not bool", name)
	}
	return bv.BoolValue, nil
}

func rowOptionalBytes(cols map[string]int, row *structpb.ListValue, name string) ([]byte, error) {
	idx, ok := cols[name]
	if !ok || idx >= len(row.GetValues()) {
		return nil, fmt.Errorf("missing column %q", name)
	}
	v := row.GetValues()[idx]
	if _, isNull := v.GetKind().(*structpb.Value_NullValue); isNull {
		return nil, nil
	}
	sv, ok := v.GetKind().(*structpb.Value_StringValue)
	if !ok {
		return nil, fmt.Errorf("column %q is not base64 string or null", name)
	}
	return base64.StdEncoding.DecodeString(sv.StringValue)
}

func columnIndex(cols []string) map[string]int {
	m := make(map[string]int, len(cols))
	for i, c := range cols {
		m[c] = i
	}
	return m
}

func reconstructCommitTx(tx capturedTx) (reconstructedTx, error) {
	out := reconstructedTx{
		leases:    map[store.LeaseRef]*reconstructedLease{},
		holdAuths: map[string]bool{},
	}
	getLease := func(ref store.LeaseRef) *reconstructedLease {
		e := out.leases[ref]
		if e == nil {
			e = &reconstructedLease{req: store.CommitRequest{Ref: ref}, packBytes: -1}
			out.leases[ref] = e
		}
		return e
	}
	for _, req := range tx.streamSQLs {
		sql := req.GetSql()
		switch {
		case isSQLUpdateOf(sql, "tr_lease"):
			if !strings.Contains(strings.ToUpper(sql), "THEN RETURN") {
				return out, fmt.Errorf("UPDATE tr_lease missing THEN RETURN: %s", sql)
			}
			setCols, err := parseUpdateSetColumns(sql)
			if err != nil {
				return out, err
			}
			out.leaseUpdates++
			out.leaseSetCols = append(out.leaseSetCols, setCols)
			if slices.Contains(setCols, "revoked") {
				out.revokedLeaseUpdates++
			}
			w, wok := sqlParamString(req, "w")
			l, lok := sqlParamString(req, "l")
			if !wok || !lok {
				return out, errors.New("UPDATE tr_lease missing @w or @l")
			}
			entry := getLease(store.LeaseRef{Workspace: w, LeaseID: l})
			if listed, ok := sqlParamInt64(req, "listed"); ok {
				ls := listed
				entry.req.HoldsListedSeq = &ls
			}
		case isSQLUpdateOf(sql, "tr_lease_donor"):
			out.donorUpdates++
		case isSQLUpdateOf(sql, "tr_credit_balance"):
			out.creditUpdates++
		}
	}
	for _, req := range tx.sqls {
		sql := req.GetSql()
		switch {
		case isSQLUpdateOf(sql, "tr_lease"):
			return out, fmt.Errorf("unexpected unary UPDATE tr_lease: %s", sql)
		case isSQLUpdateOf(sql, "tr_lease_donor"):
			out.donorUpdates++
		case isSQLUpdateOf(sql, "tr_credit_balance"):
			out.creditUpdates++
		}
	}
	for _, m := range tx.commitReq.GetMutations() {
		switch op := m.GetOperation().(type) {
		case *sppb.Mutation_InsertOrUpdate:
			w := op.InsertOrUpdate
			cols := columnIndex(w.GetColumns())
			switch w.GetTable() {
			case "tr_lease_hold":
				if len(w.GetColumns()) != 14 {
					out.badHoldColCount++
				}
				for _, row := range w.GetValues() {
					ws, err := rowString(cols, row, "workspace_id")
					if err != nil {
						return out, err
					}
					leaseID, err := rowString(cols, row, "lease_id")
					if err != nil {
						return out, err
					}
					authID, err := rowString(cols, row, "authorization_id")
					if err != nil {
						return out, err
					}
					listed, err := rowBool(cols, row, "listed")
					if err != nil {
						return out, err
					}
					hash, err := rowOptionalBytes(cols, row, "snapshot_hash")
					if err != nil {
						return out, err
					}
					usage, err := rowOptionalBytes(cols, row, "snapshot_usage")
					if err != nil {
						return out, err
					}
					basis, err := rowOptionalBytes(cols, row, "reap_basis")
					if err != nil {
						return out, err
					}
					boot, err := rowOptionalBytes(cols, row, "boot_binding")
					if err != nil {
						return out, err
					}
					entry := getLease(store.LeaseRef{Workspace: ws, LeaseID: leaseID})
					entry.req.PutHolds = append(entry.req.PutHolds, store.HoldRow{
						AuthorizationID: authID,
						Listed:          listed,
						SnapshotHash:    hash,
						SnapshotUsage:   usage,
						ReapBasis:       basis,
						Boot:            boot,
					})
					out.holdUpserts++
					if !listed {
						out.unlistedHoldUpserts++
					}
					out.holdAuths[authID] = true
				}
			case "tr_lease_handoff":
				for _, row := range w.GetValues() {
					ws, err := rowString(cols, row, "workspace_id")
					if err != nil {
						return out, err
					}
					leaseID, err := rowString(cols, row, "lease_id")
					if err != nil {
						return out, err
					}
					seqStr, err := rowString(cols, row, "chunk_seq")
					if err != nil {
						return out, err
					}
					seq, err := strconv.ParseInt(seqStr, 10, 64)
					if err != nil {
						return out, err
					}
					holds, err := rowOptionalBytes(cols, row, "holds")
					if err != nil {
						return out, err
					}
					entry := getLease(store.LeaseRef{Workspace: ws, LeaseID: leaseID})
					entry.req.PutChunks = append(entry.req.PutChunks, store.Chunk{Seq: seq, Holds: holds})
					out.chunkUpserts++
				}
			default:
				return out, fmt.Errorf("unexpected InsertOrUpdate table %q", w.GetTable())
			}
		case *sppb.Mutation_Insert:
			w := op.Insert
			if w.GetTable() != "tr_lease_winners" {
				return out, fmt.Errorf("unexpected Insert table %q", w.GetTable())
			}
			cols := columnIndex(w.GetColumns())
			for _, row := range w.GetValues() {
				ws, err := rowString(cols, row, "workspace_id")
				if err != nil {
					return out, err
				}
				leaseID, err := rowString(cols, row, "lease_id")
				if err != nil {
					return out, err
				}
				packRaw, err := rowOptionalBytes(cols, row, "pack")
				if err != nil {
					return out, err
				}
				wcStr, err := rowString(cols, row, "winner_count")
				if err != nil {
					return out, err
				}
				wc, err := strconv.ParseInt(wcStr, 10, 64)
				if err != nil {
					return out, err
				}
				var decoded struct {
					Version int            `json:"v"`
					Winners []store.Winner `json:"winners"`
				}
				if err := json.Unmarshal(packRaw, &decoded); err != nil {
					return out, err
				}
				if wc == 0 {
					return out, fmt.Errorf("lease %v inserted empty tr_lease_winners pack", store.LeaseRef{Workspace: ws, LeaseID: leaseID})
				}
				if int64(len(decoded.Winners)) != wc {
					return out, fmt.Errorf("winner_count %d != len(winners) %d", wc, len(decoded.Winners))
				}
				entry := getLease(store.LeaseRef{Workspace: ws, LeaseID: leaseID})
				entry.packBytes = len(packRaw)
				entry.hasPack = true
				entry.req.Winners = decoded.Winners
				out.winnerInserts++
				out.winnerCount += len(decoded.Winners)
			}
		case *sppb.Mutation_Delete_:
			d := op.Delete
			ks := d.GetKeySet()
			switch d.GetTable() {
			case "tr_lease_hold":
				if len(ks.GetRanges()) > 0 || ks.GetAll() {
					return out, errors.New("unexpected range/all delete on tr_lease_hold")
				}
				out.holdDeletes += len(ks.GetKeys())
			case "tr_lease_handoff":
				if len(ks.GetKeys()) > 0 || ks.GetAll() {
					return out, errors.New("unexpected point/all delete on tr_lease_handoff")
				}
				for _, kr := range ks.GetRanges() {
					sc, sok := kr.GetStartKeyType().(*sppb.KeyRange_StartClosed)
					ec, eok := kr.GetEndKeyType().(*sppb.KeyRange_EndClosed)
					if !sok || !eok || len(sc.StartClosed.GetValues()) != 2 || len(ec.EndClosed.GetValues()) != 2 {
						return out, fmt.Errorf("tr_lease_handoff delete is not a 2-key closed prefix: %v", kr)
					}
					ws := sc.StartClosed.GetValues()[0].GetStringValue()
					leaseID := sc.StartClosed.GetValues()[1].GetStringValue()
					if ec.EndClosed.GetValues()[0].GetStringValue() != ws ||
						ec.EndClosed.GetValues()[1].GetStringValue() != leaseID {
						return out, fmt.Errorf("tr_lease_handoff range endpoints differ: %v", kr)
					}
					entry := getLease(store.LeaseRef{Workspace: ws, LeaseID: leaseID})
					entry.req.DropChunks = true
					out.dropChunkDeletes++
				}
			default:
				return out, fmt.Errorf("unexpected Delete table %q", d.GetTable())
			}
		default:
			return out, fmt.Errorf("unexpected mutation op %T", m.GetOperation())
		}
	}
	for _, entry := range out.leases {
		out.estMut = store.SatAdd(out.estMut, entry.req.WriteMutations())
		out.estBytes = store.SatAdd(out.estBytes, entry.req.WriteBytes(entry.packBytes))
	}
	return out, nil
}

func btoi(b bool) int {
	if b {
		return 1
	}
	return 0
}

// TestAuditorTxTrackerOffline verifies the unary and stream transaction
// correlation interceptors and CommitRequest reconstruction against the real
// pinned Spanner client over bufconn (including MultiplexedSessionRetry without
// mutations, failed-attempt exclusion, explicit BeginTransaction, and
// waitForManifest before and after the final Commit response).
func TestAuditorTxTrackerOffline(t *testing.T) {
	for _, dropChunks := range []bool{false, true} {
		t.Run(fmt.Sprintf("dropChunks_%v", dropChunks), func(t *testing.T) {
			endsWithinAMinute(t)
			ref := store.LeaseRef{Workspace: "ws-track", LeaseID: "L-track"}
			tr := newAuditorTxTracker()
			fake, s := newFakeCommitStore(t, ref, 4_000,
				option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(tr.unary)),
				option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(tr.stream)),
			)
			commitTS := time.Date(2026, 12, 16, 1, 5, 30, 0, time.UTC)
			var commitCalls atomic.Int32
			finalEntered := make(chan struct{})
			releaseFinal := make(chan struct{})
			openFinal := sync.OnceFunc(func() { close(releaseFinal) })
			defer openFinal()
			var finalOnce sync.Once
			fake.Configure(func(h *storetest.FakeHandlers) {
				h.Commit = func(_ context.Context, req *sppb.CommitRequest) (*sppb.CommitResponse, error) {
					n := commitCalls.Add(1)
					switch n {
					case 1:
						// Failed attempt must be excluded.
						return nil, status.Error(codes.InvalidArgument, "injected")
					case 2:
						// Intermediate MultiplexedSessionRetry carries no final timestamp and
						// must not satisfy waitForManifest.
						return &sppb.CommitResponse{
							MultiplexedSessionRetry: &sppb.CommitResponse_PrecommitToken{
								PrecommitToken: &sppb.MultiplexedSessionPrecommitToken{PrecommitToken: []byte("tok")},
							},
						}, nil
					default:
						finalOnce.Do(func() { close(finalEntered) })
						<-releaseFinal
						return &sppb.CommitResponse{
							CommitTimestamp: timestamppb.New(commitTS),
							CommitStats:     &sppb.CommitResponse_CommitStats{MutationCount: 1800},
						}, nil
					}
				}
			})

			holds := make([]store.HoldRow, 100)
			for i := range 100 {
				h := store.HoldRow{
					AuthorizationID: fmt.Sprintf("auth-%03d", i+1),
					Estimate:        40,
					Deadline:        commitTS.Add(time.Hour),
					Listed:          true,
					Boot:            []byte("boot"),
				}
				if i < 10 {
					sum := sha256.Sum256([]byte(fmt.Sprintf("h-%d/1", i+1)))
					h.SnapshotSeq = spanner.NullInt64{Int64: 1, Valid: true}
					h.SnapshotHash = sum[:]
					h.SnapshotUsage = []byte(`{"tokens":0}`)
					h.RunningCharge = spanner.NullInt64{Int64: 0, Valid: true}
					h.SnapshotOwnerSeq = spanner.NullInt64{Int64: int64(i + 1), Valid: true}
					h.ReapBasis = []byte("terms")
				}
				holds[i] = h
			}
			listedSeq := int64(12)
			req := store.CommitRequest{
				Ref:            ref,
				ReadVersion:    0,
				AppliedSeq:     12,
				PutHolds:       holds,
				HoldsListedSeq: &listedSeq,
				DropChunks:     dropChunks,
			}

			// First call fails and must not appear in committedFastpathTxs.
			if _, _, err := s.Commit(context.Background(), []store.CommitRequest{req}); err == nil {
				t.Fatal("expected first commit to fail")
			}
			if got := tr.committedFastpathTxs(); len(got) != 0 {
				t.Fatalf("failed commit recorded as committed: %d", len(got))
			}

			// Second call gets MultiplexedSessionRetry (call 2), then blocks until released (call 3).
			var gotStat store.CommitStat
			commitErr := make(chan error, 1)
			commitFinished := make(chan struct{})
			go func() {
				defer close(commitFinished)
				ctx := store.WithCommitStatSink(context.Background(), func(st store.CommitStat) { gotStat = st })
				_, _, err := s.Commit(ctx, []store.CommitRequest{req})
				commitErr <- err
			}()
			defer func() {
				openFinal()
				<-commitFinished
			}()
			// Wait until call 3 starts so the client and tr.unary have already
			// processed call 2's intermediate MultiplexedSessionRetry response.
			select {
			case <-finalEntered:
			case <-time.After(time.Minute):
				t.Fatal("retry commit call 3 did not start")
			}
			// The wait ends as its context did, at a deadline or cancelled.
			late, cancelLate := context.WithDeadline(context.Background(), time.Unix(0, 0))
			defer cancelLate()
			canceledCtx, cancelNow := context.WithCancel(context.Background())
			cancelNow()
			for want, ended := range map[error]context.Context{context.DeadlineExceeded: late,
				context.Canceled: canceledCtx} {
				if _, err := tr.waitForManifest(ended, ref, listedSeq); !errors.Is(err, want) {
					t.Fatalf("waitForManifest satisfied by intermediate retry: %v, want %v", err, want)
				}
			}

			waiting := make(chan struct{})
			tr.mu.Lock()
			tr.onWait = sync.OnceFunc(func() { close(waiting) })
			tr.mu.Unlock()
			waitDone := make(chan capturedTx, 1)
			waitErr := make(chan error, 1)
			go func() {
				wctx, cancelW := context.WithTimeout(context.Background(), time.Minute)
				defer cancelW()
				tx, err := tr.waitForManifest(wctx, ref, listedSeq)
				waitErr <- err
				waitDone <- tx
			}()
			select {
			case <-waiting:
			case <-time.After(time.Minute):
				t.Fatal("waitForManifest did not begin waiting")
			}
			select {
			case err := <-waitErr:
				t.Fatalf("waitForManifest returned before final commit: %v", err)
			default:
			}
			openFinal()
			if err := <-commitErr; err != nil {
				t.Fatalf("second commit failed: %v", err)
			}
			if err := <-waitErr; err != nil {
				t.Fatalf("waitForManifest failed: %v", err)
			}
			tx := <-waitDone

			// Calling waitForManifest after the final response returns immediately.
			afterCtx, cancelAfter := context.WithTimeout(context.Background(), time.Minute)
			defer cancelAfter()
			if _, err := tr.waitForManifest(afterCtx, ref, listedSeq); err != nil {
				t.Fatalf("post-commit waitForManifest failed: %v", err)
			}
			if commitCalls.Load() != 3 {
				t.Fatalf("commitCalls = %d, want 3", commitCalls.Load())
			}
			if got := tr.committedFastpathTxs(); len(got) != 1 {
				t.Fatalf("committedFastpathTxs = %d, want 1", len(got))
			}
			rec, err := reconstructCommitTx(tx)
			if err != nil {
				t.Fatalf("reconstructCommitTx: %v", err)
			}
			wantMut := 18*100 + 26 + 12 + btoi(dropChunks)
			if rec.holdUpserts != 100 || rec.badHoldColCount != 0 || rec.unlistedHoldUpserts != 0 ||
				rec.leaseUpdates != 1 || rec.revokedLeaseUpdates != 0 || rec.donorUpdates != 0 ||
				rec.creditUpdates != 0 || rec.winnerInserts != 0 || rec.winnerCount != 0 ||
				rec.dropChunkDeletes != btoi(dropChunks) || rec.chunkUpserts != 0 {
				t.Fatalf("unexpected reconstructed counts: %+v", rec)
			}
			if len(rec.leaseSetCols) != 1 || !slices.Equal(rec.leaseSetCols[0], expectedFaultFreeLeaseSetCols) {
				t.Fatalf("captured tr_lease SET cols = %v, want %v", rec.leaseSetCols, expectedFaultFreeLeaseSetCols)
			}
			leaseUpdateWrites := len(rec.leaseSetCols[0]) + 10 + 2
			observedWrites := 18*rec.holdUpserts + leaseUpdateWrites + 12*rec.winnerInserts + btoi(dropChunks) + 7*rec.chunkUpserts
			if observedWrites != 18*100+25+btoi(dropChunks) || observedWrites > rec.estMut {
				t.Fatalf("observedWrites = %d (leaseUpdateWrites=%d) estMut = %d", observedWrites, leaseUpdateWrites, rec.estMut)
			}
			if rec.estMut != wantMut || rec.estMut != gotStat.EstMutations || rec.estBytes != gotStat.EstBytes {
				t.Fatalf("est=(%d mut, %d B) want=(%d mut) stat=(%d mut, %d B)",
					rec.estMut, rec.estBytes, wantMut, gotStat.EstMutations, gotStat.EstBytes)
			}
			if tx.txTag != "fastpath-commit-v2" || !tx.commitReq.GetReturnCommitStats() || len(tx.reads) != 1 {
				t.Fatalf("tx metadata: tag=%q returnStats=%v reads=%d",
					tx.txTag, tx.commitReq.GetReturnCommitStats(), len(tx.reads))
			}
			dmlProtoBytes := 0
			for _, sq := range append(slices.Clone(tx.streamSQLs), tx.sqls...) {
				if isSQLUpdateOf(sq.GetSql(), "tr_lease") || isSQLUpdateOf(sq.GetSql(), "tr_lease_donor") ||
					isSQLUpdateOf(sq.GetSql(), "tr_credit_balance") {
					dmlProtoBytes += proto.Size(sq)
				}
			}
			if wire := proto.Size(tx.commitReq); wire+dmlProtoBytes > rec.estBytes || dmlProtoBytes == 0 {
				t.Fatalf("wire=%d dmlProtoBytes=%d estBytes=%d", wire, dmlProtoBytes, rec.estBytes)
			}
			if gotStat.MaxManifestHolds != 100 {
				t.Fatalf("MaxManifestHolds = %d, want 100", gotStat.MaxManifestHolds)
			}

			// Verify AuditFault appends revoked as the 14th captured SET column (14 + 10 + 2 = 26).
			if !dropChunks {
				trFault := newAuditorTxTracker()
				_, sFault := newFakeCommitStore(t, ref, 4_000,
					option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(trFault.unary)),
					option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(trFault.stream)),
				)
				faultSeq := int64(5)
				if _, _, err := sFault.Commit(context.Background(), []store.CommitRequest{{
					Ref: ref, ReadVersion: 0, AppliedSeq: 5, AuditFault: &faultSeq,
				}}); err != nil {
					t.Fatalf("fault commit: %v", err)
				}
				ftxs := trFault.committedFastpathTxs()
				if len(ftxs) != 1 {
					t.Fatalf("fault committed txs = %d, want 1", len(ftxs))
				}
				frec, err := reconstructCommitTx(ftxs[0])
				if err != nil {
					t.Fatalf("reconstruct fault tx: %v", err)
				}
				if frec.revokedLeaseUpdates != 1 || len(frec.leaseSetCols) != 1 ||
					!slices.Equal(frec.leaseSetCols[0], expectedRevokedLeaseSetCols) {
					t.Fatalf("fault tr_lease SET cols = %v (revoked=%d), want %v",
						frec.leaseSetCols, frec.revokedLeaseUpdates, expectedRevokedLeaseSetCols)
				}
				if got := len(frec.leaseSetCols[0]) + 10 + 2; got != 26 {
					t.Fatalf("fault leaseUpdateWrites = %d, want 26", got)
				}
				// Verify parseUpdateSetColumns ignores revoked inside WHERE and rejects duplicates.
				whereCols, err := parseUpdateSetColumns("UPDATE tr_lease SET a = COALESCE(a, 1), b = 'revoked,x' WHERE revoked = FALSE")
				if err != nil || !slices.Equal(whereCols, []string{"a", "b"}) {
					t.Fatalf("parseUpdateSetColumns(WHERE) = (%v, %v), want [a b]", whereCols, err)
				}
				if _, err := parseUpdateSetColumns("UPDATE tr_lease SET a = 1, a = 2 WHERE id = 1"); err == nil {
					t.Fatal("parseUpdateSetColumns accepted duplicate column")
				}
			}

			// Also verify explicit BeginTransaction correlation (reply.(*sppb.Transaction).GetId()).
			if err := tr.unary(context.Background(), "/spanner/BeginTransaction",
				&sppb.BeginTransactionRequest{Session: "s-explicit"},
				&sppb.Transaction{Id: []byte("tx-explicit")}, nil,
				func(context.Context, string, any, any, *grpc.ClientConn, ...grpc.CallOption) error { return nil }); err != nil {
				t.Fatal(err)
			}
			tr.mu.Lock()
			ex := tr.txs[txIDKey{session: "s-explicit", id: "tx-explicit"}]
			okEx := ex != nil && ex.explicitBegin
			tr.mu.Unlock()
			if !okEx {
				t.Fatal("explicit BeginTransaction txID was not recorded")
			}
		})
	}
}

// TestPartsAuditorEmitsTallyLineOnShutdownOffline exercises Run -> parts.auditor
// -> InitTally / auditorDone / auditor tally goroutine end-to-end without the
// emulator or loopback TCP connections, verifying a startup-partial/shutdown
// "fastpath auditor: window_end=" summary line is logged when Run stops.
func TestPartsAuditorEmitsTallyLineOnShutdownOffline(t *testing.T) {
	ctx := context.Background()
	_, spClient := storetest.StartFakeSpanner(t)

	psSrv := pstest.NewServer()
	t.Cleanup(func() { _ = psSrv.Close() })
	lis := bufconn.Listen(1 << 20)
	gsrv := grpc.NewServer()
	pubsubpb.RegisterPublisherServer(gsrv, &psSrv.GServer)
	pubsubpb.RegisterSubscriberServer(gsrv, &psSrv.GServer)
	go func() { _ = gsrv.Serve(lis) }()
	t.Cleanup(func() {
		gsrv.Stop()
		_ = lis.Close()
	})
	pulled := make(chan struct{})
	var pullOnce sync.Once
	conn, err := grpc.NewClient("passthrough:///bufnet",
		grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) { return lis.DialContext(ctx) }),
		grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn,
			method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
			if strings.HasSuffix(method, "/StreamingPull") {
				pullOnce.Do(func() { close(pulled) })
			}
			return streamer(ctx, desc, cc, method, opts...)
		}),
	)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	psClient, err := pubsub.NewClient(ctx, "spike", option.WithGRPCConn(conn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = psClient.Close() })
	for _, x := range []struct {
		topic, sub string
		ordered    bool
	}{{"settle-log", "auditor", true}, {"records", "stager", false}} {
		topic := "projects/spike/topics/" + x.topic
		if _, err := psClient.TopicAdminClient.CreateTopic(ctx, &pubsubpb.Topic{Name: topic}); err != nil {
			t.Fatal(err)
		}
		if _, err := psClient.SubscriptionAdminClient.CreateSubscription(ctx, &pubsubpb.Subscription{
			Name: "projects/spike/subscriptions/" + x.sub, Topic: topic, EnableMessageOrdering: x.ordered,
			AckDeadlineSeconds: 10}); err != nil {
			t.Fatal(err)
		}
	}

	logBuf := &lines{}
	saved := log.Writer()
	log.SetOutput(logBuf)
	t.Cleanup(func() { log.SetOutput(saved) })

	cfg := startConfig(t, false, &stallingRing{})
	// Unlike the startup stubs, this client takes real sessions over bufconn.
	// Warm it as in production before StreamingPull can cancel the first sweep.
	cfg.warm = nil
	cfg.Region = "us-central1"
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
		"projects/spike/subscriptions/stager"
	cfg.Runtime.CommitEvery = time.Hour
	cfg.Runtime.RetireEvery = time.Hour
	cfg.Ticker.Every = time.Hour
	cfg.Pending.Every = time.Hour

	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	doneFinished := make(chan struct{})
	go func() {
		defer close(doneFinished)
		done <- Run(runCtx, cfg, Clients{Spanner: spClient, PubSub: psClient})
	}()
	defer func() {
		cancel()
		select {
		case <-doneFinished:
		case <-time.After(time.Minute):
			t.Error("Run did not return")
		}
	}()
	select {
	case <-pulled:
	case <-time.After(time.Minute):
		cancel()
		t.Fatal("auditor subscription did not start StreamingPull")
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Run returned %v", err)
		}
	case <-time.After(time.Minute):
		t.Fatal("Run did not shut down")
	}
	raw, parsed, err := extractAuditorTallyLines(logBuf.String())
	if err != nil {
		t.Fatalf("extractAuditorTallyLines: %v\nlog:\n%s", err, logBuf.String())
	}
	if len(parsed) == 0 {
		t.Fatalf("expected at least one fastpath auditor summary line on shutdown; log:\n%s", logBuf.String())
	}
	if !strings.Contains(raw[0], "fastpath auditor: window_end=") {
		t.Fatalf("first line missing predicate: %q", raw[0])
	}
	if parsed[0].PeriodSeconds < 0 || parsed[0].PeriodSeconds > 59 {
		t.Fatalf("startup period_s = %d, want 0..59", parsed[0].PeriodSeconds)
	}
}

// TestForcedHandoff100OpenHolds is the mandatory controlled large-manifest
// integration fixture covering the 100-open-hold forced-handoff shape (10
// heartbeating streams and 90 non-heartbeating holds on one 4,000-microdollar
// lease with exhausted free allocation, zero top-ups, and zero settles).
func TestForcedHandoff100OpenHolds(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	dbName := storetest.UniqueID("handoff100")
	db, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)

	tracker := newAuditorTxTracker()
	auditorDB, err := emulator.Client(ctx, dbName,
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(tracker.unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(tracker.stream)),
	)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(auditorDB.Close)

	logBuf := &lines{}
	savedLog := log.Writer()
	log.SetOutput(logBuf)
	t.Cleanup(func() { log.SetOutput(savedLog) })

	type recordedAlert struct{ subject, what string }
	var alertMu sync.Mutex
	var alerts []recordedAlert
	onAlert := func(subject, what string) {
		alertMu.Lock()
		alerts = append(alerts, recordedAlert{subject: subject, what: what})
		alertMu.Unlock()
	}

	a, b, stops, stopAuditor, ws := twoNodesWithAuditor(t, db, auditorDB, func(isOwner bool, cfg *Config) {
		if isOwner {
			cfg.Owner.Overrun = nil
			cfg.Owner.TopUps.Min = 4_000
			cfg.Owner.TopUps.Max = 4_000
			cfg.Owner.TopUps.LowWater = 0
			cfg.Owner.TopUps.Cooldown = time.Hour
		} else {
			cfg.Owner.TopUps = owner.TopUps{}
		}
	}, onAlert)

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + a.Addr().String()}
	sendHeartbeat1 := func(i int, envelope string) {
		t.Helper()
		hash := sha256.Sum256([]byte(fmt.Sprintf("h-%d/1", i)))
		got, err := gw.Heartbeat(ctx, frontdoor.HeartbeatOf{
			Envelope:   envelope,
			GatewaySeq: 1,
			Hash:       hash[:],
			Basis:      []byte("terms"),
			Echoed:     time.Time{},
		})
		if err != nil || got.Status != frontdoor.Accepted {
			t.Fatalf("hold %d heartbeat 1: %+v %v", i, got, err)
		}
	}

	var first frontdoor.Authorized
	var firstEnv frontdoor.Envelope
	eventually(t, 20*time.Second, "hold 1 stream admitted by owner b", func() (bool, error) {
		got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{
			Workspace: ws,
			Request:   "h-1",
			Estimate:  40,
			Stream:    true,
			Boot:      []byte("boot"),
		})
		if err != nil || got.Status != frontdoor.Admitted {
			return false, nil
		}
		e, err := frontdoor.Open(key, got.Envelope)
		if err != nil || e.Owner != b.Addr().String() {
			return false, err
		}
		first, firstEnv = got, e
		return true, nil
	})
	leaseID := firstEnv.Lease
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	wantAuths := map[string]bool{firstEnv.Auth: true}
	sendHeartbeat1(1, first.Envelope)

	for i := 2; i <= 100; i++ {
		stream := i <= 10
		got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{
			Workspace: ws,
			Request:   fmt.Sprintf("h-%d", i),
			Estimate:  40,
			Stream:    stream,
			Boot:      []byte("boot"),
		})
		if err != nil || got.Status != frontdoor.Admitted {
			t.Fatalf("hold %d authorize: %+v %v", i, got, err)
		}
		e, err := frontdoor.Open(key, got.Envelope)
		if err != nil {
			t.Fatalf("hold %d open envelope: %v", i, err)
		}
		if e.Owner != b.Addr().String() || e.Lease != leaseID {
			t.Fatalf("hold %d envelope owner=%s lease=%s, want owner=%s lease=%s",
				i, e.Owner, e.Lease, b.Addr().String(), leaseID)
		}
		wantAuths[e.Auth] = true
		if stream {
			sendHeartbeat1(i, got.Envelope)
		}
	}
	if len(wantAuths) != 100 {
		t.Fatalf("distinct auths = %d, want 100", len(wantAuths))
	}

	countWorkspaceLeases := func() (int, string, int64) {
		t.Helper()
		var n int
		var gotLease string
		var gotAlloc int64
		err := db.Single().Query(ctx, spanner.Statement{
			SQL:    "SELECT lease_id, allocation FROM tr_lease WHERE workspace_id = @w",
			Params: map[string]any{"w": ws},
		}).Do(func(row *spanner.Row) error {
			n++
			return row.Columns(&gotLease, &gotAlloc)
		})
		if err != nil {
			t.Fatalf("query tr_lease: %v", err)
		}
		return n, gotLease, gotAlloc
	}
	if n, gotLease, gotAlloc := countWorkspaceLeases(); n != 1 || gotLease != leaseID || gotAlloc != 4_000 {
		t.Fatalf("before handoff tr_lease rows=%d lease=%s alloc=%d, want 1 %s 4000", n, gotLease, gotAlloc, leaseID)
	}

	// Trigger forced exit on owner b (invokes Owner.Handoff).
	stops[b]()

	s, err := store.New(db, config(a).Store)
	if err != nil {
		t.Fatal(err)
	}
	var listedSeq int64
	eventually(t, 30*time.Second, "all 100 listed holds durable", func() (bool, error) {
		loaded, err := s.Load(ctx, ref)
		if err != nil || !loaded.Lease.HoldsListedSeq.Valid || len(loaded.Holds) != 100 {
			return false, err
		}
		if loaded.Lease.Returned != 0 {
			return false, fmt.Errorf("unexpected Returned = %d", loaded.Lease.Returned)
		}
		seen := make(map[string]bool, 100)
		for _, h := range loaded.Holds {
			if !h.Listed {
				return false, nil
			}
			seen[h.AuthorizationID] = true
		}
		if !reflect.DeepEqual(seen, wantAuths) {
			return false, fmt.Errorf("stored hold auths mismatch: got %d, want 100", len(seen))
		}
		listedSeq = loaded.Lease.HoldsListedSeq.Int64
		return true, nil
	})
	if n, _, _ := countWorkspaceLeases(); n != 1 {
		t.Fatalf("after handoff tr_lease rows = %d, want 1", n)
	}

	// Wait for the final intercepted successful Commit response before stopping
	// the auditor so its shutdown flush runs after publication.
	waitCtx, cancelWait := context.WithTimeout(ctx, 30*time.Second)
	manifestTx, err := tracker.waitForManifest(waitCtx, ref, listedSeq)
	cancelWait()
	if err != nil {
		t.Fatalf("waiting for final manifest Commit response: %v", err)
	}

	stopAuditor()

	committedTxs := tracker.committedFastpathTxs()
	manifestMatches := 0
	for i := range committedTxs {
		if txMatchesManifest(&committedTxs[i], ref, listedSeq) {
			manifestMatches++
		}
	}
	if manifestMatches != 1 {
		t.Fatalf("committed manifest transactions = %d, want 1", manifestMatches)
	}
	if manifestTx.txTag != "fastpath-commit-v2" {
		t.Fatalf("transaction_tag = %q, want fastpath-commit-v2", manifestTx.txTag)
	}
	if !manifestTx.commitReq.GetReturnCommitStats() {
		t.Fatal("ReturnCommitStats = false, want true")
	}

	rec, err := reconstructCommitTx(manifestTx)
	if err != nil {
		t.Fatalf("reconstruct manifest tx: %v", err)
	}
	if len(rec.leases) != 1 {
		t.Fatalf("manifest tx lease count = %d, want 1", len(rec.leases))
	}
	if rec.holdUpserts != 100 || rec.badHoldColCount != 0 || rec.unlistedHoldUpserts != 0 ||
		!reflect.DeepEqual(rec.holdAuths, wantAuths) {
		t.Fatalf("manifest hold upserts=%d badCols=%d unlisted=%d distinctAuths=%d",
			rec.holdUpserts, rec.badHoldColCount, rec.unlistedHoldUpserts, len(rec.holdAuths))
	}
	if rec.leaseUpdates != 1 || rec.revokedLeaseUpdates != 0 {
		t.Fatalf("manifest lease updates=%d revoked=%d, want 1 and 0", rec.leaseUpdates, rec.revokedLeaseUpdates)
	}
	if rec.donorUpdates != 0 || rec.creditUpdates != 0 {
		t.Fatalf("manifest donorUpdates=%d creditUpdates=%d, want 0 and 0", rec.donorUpdates, rec.creditUpdates)
	}
	if rec.winnerInserts != 0 || rec.winnerCount != 0 || rec.holdDeletes != 0 {
		t.Fatalf("manifest winnerInserts=%d winnerCount=%d holdDeletes=%d, want 0, 0, 0",
			rec.winnerInserts, rec.winnerCount, rec.holdDeletes)
	}
	if entry, ok := rec.leases[ref]; !ok || entry.hasPack {
		t.Fatalf("manifest lease entry = %+v, want no pack insert", entry)
	}
	if (rec.dropChunkDeletes != 0 && rec.dropChunkDeletes != 1) || rec.chunkUpserts != 0 {
		t.Fatalf("manifest dropChunkDeletes=%d chunkUpserts=%d, want 0|1 and 0",
			rec.dropChunkDeletes, rec.chunkUpserts)
	}
	if len(rec.leaseSetCols) != 1 || !slices.Equal(rec.leaseSetCols[0], expectedFaultFreeLeaseSetCols) {
		t.Fatalf("captured tr_lease SET cols = %v, want %v", rec.leaseSetCols, expectedFaultFreeLeaseSetCols)
	}
	hasDropChunks := rec.dropChunkDeletes == 1
	// Observed documented write total derives the UPDATE tr_lease mutation count
	// from the captured SET column list (len + 10 default + 2 PK); the estimator
	// reserves 26 (14 + 10 + 2) plus 12 for a winner pack as an upper bound.
	leaseUpdateWrites := len(rec.leaseSetCols[0]) + 10 + 2
	observedWrites := 18*rec.holdUpserts + leaseUpdateWrites + 12*rec.winnerInserts + btoi(hasDropChunks) + 7*rec.chunkUpserts
	wantEstMut := 18*rec.holdUpserts + 26 + 12 + btoi(hasDropChunks) + 7*rec.chunkUpserts
	if rec.estMut != wantEstMut {
		t.Fatalf("txEstMut = %d, want %d (hasDropChunks=%v)", rec.estMut, wantEstMut, hasDropChunks)
	}
	if observedWrites > rec.estMut {
		t.Fatalf("observedWrites %d > txEstMut %d", observedWrites, rec.estMut)
	}
	if wire := proto.Size(manifestTx.commitReq); wire > rec.estBytes {
		t.Fatalf("proto.Size(commitReq) = %d > txEstBytes = %d", wire, rec.estBytes)
	}
	if stats := manifestTx.commitResp.GetCommitStats(); stats != nil {
		if stats.GetMutationCount() > int64(rec.estMut) {
			t.Fatalf("CommitStats.MutationCount = %d > txEstMut = %d", stats.GetMutationCount(), rec.estMut)
		}
	}

	_, tallies, err := extractAuditorTallyLines(logBuf.String())
	if err != nil {
		t.Fatalf("parse auditor tally lines: %v\nlog:\n%s", err, logBuf.String())
	}
	if len(tallies) == 0 {
		t.Fatalf("no fastpath auditor summary lines collected; log:\n%s", logBuf.String())
	}
	wantEnd := tallyMinuteEnd(manifestTx.commitTS)
	var manifestSummary auditor.Tally
	foundSummary := false
	var sumManifest100, sumUnderest, sumFailures, sumMalformed int64
	for _, tl := range tallies {
		if tl.Attempts != tl.Successes+tl.Failures+tl.Skipped {
			t.Fatalf("tally attempts identity violated: %+v", tl)
		}
		if tl.AcceptedEntries != tl.CommittedLeases+tl.Refusals+tl.Malformed {
			t.Fatalf("tally accepted_entries identity violated: %+v", tl)
		}
		sumManifest100 += tl.ShapeManifest100
		sumUnderest += tl.Underestimates
		sumFailures += tl.Failures
		sumMalformed += tl.Malformed
		if tl.WindowEnd.Equal(wantEnd) {
			if foundSummary {
				t.Fatalf("duplicate summary line for window_end=%v", wantEnd)
			}
			manifestSummary = tl
			foundSummary = true
		}
	}
	if !foundSummary {
		t.Fatalf("missing summary line for minuteEnd(%v) = %v; got %d lines", manifestTx.commitTS, wantEnd, len(tallies))
	}
	if manifestSummary.EstMutMax < int64(rec.estMut) || manifestSummary.EstBytesMax < int64(rec.estBytes) {
		t.Fatalf("summary maxima (%d mut, %d B) < manifest tx (%d mut, %d B)",
			manifestSummary.EstMutMax, manifestSummary.EstBytesMax, rec.estMut, rec.estBytes)
	}
	if stats := manifestTx.commitResp.GetCommitStats(); stats != nil {
		if manifestSummary.ActualMutMax < stats.GetMutationCount() {
			t.Fatalf("summary actual_mut_max %d < CommitStats.MutationCount %d",
				manifestSummary.ActualMutMax, stats.GetMutationCount())
		}
	}

	maxCapturedEstMut := 0
	allSameMinuteReconstructable := true
	for _, tx := range committedTxs {
		if !tallyMinuteEnd(tx.commitTS).Equal(wantEnd) {
			continue
		}
		rt, err := reconstructCommitTx(tx)
		if err != nil || rt.donorUpdates > 0 || rt.creditUpdates > 0 {
			allSameMinuteReconstructable = false
			break
		}
		if rt.estMut > maxCapturedEstMut {
			maxCapturedEstMut = rt.estMut
		}
	}
	if allSameMinuteReconstructable && rec.estMut == maxCapturedEstMut &&
		manifestSummary.EstMutMax != int64(rec.estMut) {
		t.Fatalf("summary est_mut_max = %d, want exact %d (maxCapturedEstMut)", manifestSummary.EstMutMax, rec.estMut)
	}

	if sumManifest100 < 1 || sumUnderest != 0 || sumFailures != 0 || sumMalformed != 0 {
		t.Fatalf("summary sums: shape_manifest_100=%d underestimates=%d failures=%d malformed=%d",
			sumManifest100, sumUnderest, sumFailures, sumMalformed)
	}

	alertMu.Lock()
	gotAlerts := slices.Clone(alerts)
	alertMu.Unlock()
	if len(gotAlerts) != 0 {
		t.Fatalf("expected zero auditor alerts, got %+v", gotAlerts)
	}
}

type viewStub struct {
	view   ring.View
	readAt time.Time
}

func (v viewStub) View() (ring.View, time.Time) { return v.view, v.readAt }

// TestAuditorRankCases checks auditorRank across healthy views, stale or
// missing views, empty auditor sets, leaving members, missing rows, non-live
// rows and withdrawn rows.
func TestAuditorRankCases(t *testing.T) {
	now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	since := func(read time.Time) time.Duration { return now.Sub(read) }
	const maxAge = time.Minute

	self, peer1, peer2 := "self:1", "peer1:1", "peer2:1"
	serving := func(addr string, roles ...string) store.Member {
		return store.Member{Address: addr, Roles: roles, State: store.Serving, Live: true}
	}
	vTwo := ring.View{Members: []store.Member{serving(self, ring.AuditorRole), serving(peer1, ring.AuditorRole)}}
	var selfFirst, peerFirst string
	for i := 0; selfFirst == "" || peerFirst == ""; i++ {
		id := fmt.Sprintf("lease-%d", i)
		r, _ := vTwo.Rank(ring.AuditorRole, self, id)
		if r == 0 && selfFirst == "" {
			selfFirst = id
		}
		if r == 1 && peerFirst == "" {
			peerFirst = id
		}
	}

	// Fresh view with two serving auditors divides leases by ring rank.
	fresh := auditorRank(viewStub{view: vTwo, readAt: now.Add(-maxAge)}, self, maxAge, since)
	if r, of := fresh(selfFirst); r != 0 || of != 2 {
		t.Fatalf("fresh selfFirst: got (%d, %d), want (0, 2)", r, of)
	}
	if r, of := fresh(peerFirst); r != 1 || of != 2 {
		t.Fatalf("fresh peerFirst: got (%d, %d), want (1, 2)", r, of)
	}

	// Untrusted view (too old or zero readAt) falls back to (0, 1).
	for name, stub := range map[string]viewStub{
		"stale": {view: vTwo, readAt: now.Add(-maxAge - time.Nanosecond)},
		"zero":  {view: vTwo, readAt: time.Time{}},
	} {
		fn := auditorRank(stub, self, maxAge, since)
		if r, of := fn(peerFirst); r != 0 || of != 1 {
			t.Fatalf("%s view: got (%d, %d), want (0, 1)", name, r, of)
		}
	}

	// No live serving member with the auditor role falls back to (0, 1), even
	// when this process is leaving.
	for name, members := range map[string][]store.Member{
		"empty":        nil,
		"owners_only":  {serving(self, ring.OwnerRole), serving(peer1, ring.OwnerRole)},
		"only_leaving": {{Address: self, Roles: []string{ring.AuditorRole}, State: store.Leaving, Live: true}},
	} {
		fn := auditorRank(viewStub{view: ring.View{Members: members}, readAt: now}, self, maxAge, since)
		if r, of := fn(peerFirst); r != 0 || of != 1 {
			t.Fatalf("%s: got (%d, %d), want (0, 1)", name, r, of)
		}
	}

	// A process that is leaving while other serving auditors are live takes
	// the place after the last.
	leavingView := ring.View{Members: []store.Member{
		{Address: self, Roles: []string{ring.AuditorRole}, State: store.Leaving, Live: true},
		serving(peer1, ring.AuditorRole),
		serving(peer2, ring.AuditorRole),
	}}
	leavingFn := auditorRank(viewStub{view: leavingView, readAt: now}, self, maxAge, since)
	if r, of := leavingFn(selfFirst); r != 2 || of != 2 {
		t.Fatalf("leaving with two serving peers: got (%d, %d), want (2, 2)", r, of)
	}

	// Not among serving auditors and not leaving (row absent, not live, or
	// withdrawn) chooses the safe side: (0, 1).
	for name, members := range map[string][]store.Member{
		"row_absent": {serving(peer1, ring.AuditorRole), serving(peer2, ring.AuditorRole)},
		"not_live": {
			{Address: self, Roles: []string{ring.AuditorRole}, State: store.Serving, Live: false},
			serving(peer1, ring.AuditorRole),
		},
		"withdrawn": {
			{Address: self, Roles: []string{ring.OwnerRole, ring.AuditorRole}, State: store.Withdrawn, Live: true},
			serving(peer1, ring.AuditorRole),
		},
	} {
		fn := auditorRank(viewStub{view: ring.View{Members: members}, readAt: now}, self, maxAge, since)
		if r, of := fn(peerFirst); r != 0 || of != 1 {
			t.Fatalf("%s: got (%d, %d), want (0, 1)", name, r, of)
		}
	}
}

type countingRing struct {
	mu        sync.Mutex
	members   []store.Member
	reads     int
	lastState string
	leftOnce  sync.Once
	left      chan struct{}
}

func (r *countingRing) Join(context.Context, string, []string) (int64, time.Time, error) {
	return 1, time.Now(), nil
}

func (r *countingRing) Heartbeat(_ context.Context, _ string, _ int64, state string) (bool, time.Time, error) {
	r.mu.Lock()
	r.lastState = state
	r.mu.Unlock()
	if state == store.Leaving && r.left != nil {
		r.leftOnce.Do(func() { close(r.left) })
	}
	return true, time.Now(), nil
}

func (r *countingRing) Members(context.Context) ([]store.Member, time.Time, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.reads++
	return slices.Clone(r.members), time.Now(), nil
}

// TestAuditorDivisionWiringAndDefaults checks that Defaults sets TakeOver,
// agreed copies Store.Skew to Ticker.Skew, an admission+auditor process shares
// one membership watcher, an auditor-alone process starts one, and both wire
// Rank into Ticker and Pending.
func TestAuditorDivisionWiringAndDefaults(t *testing.T) {
	def := Defaults()
	if def.Pending.TakeOver != auditor.DefaultTakeOver {
		t.Fatalf("Defaults().Pending.TakeOver = %v, want %v", def.Pending.TakeOver, auditor.DefaultTakeOver)
	}
	def.Store.Skew = 3 * time.Second
	if got := def.agreed(); got.Ticker.Skew != 3*time.Second {
		t.Fatalf("agreed().Ticker.Skew = %v, want 3s", got.Ticker.Skew)
	}
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, tc := range []struct {
		name      string
		admission bool
	}{
		{"admission_and_auditor_share_watcher", true},
		{"auditor_alone_starts_watcher", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			endsWithinAMinute(t)
			ps := pubSub(t)
			cfg := Defaults()
			cfg.Admission, cfg.Auditor = tc.admission, true
			cfg.Region, cfg.Key = "us-central1", key
			cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
			cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
				"projects/spike/subscriptions/stager"
			cfg.CompareRecords = false
			cfg.Ring, cfg.Switch = time.Hour, time.Hour
			cfg.Ticker.Every, cfg.Pending.Every, cfg.Runtime.CommitEvery = time.Hour, time.Hour, time.Hour
			cfg.HandOff = 0
			if tc.admission {
				ln := listen(t)
				cfg.Listener, cfg.Address = ln, ln.Addr().String()
			} else {
				cfg.Address = "auditor-alone:1"
			}
			peer := "peer-auditor:1"
			ringStore := &countingRing{
				members: []store.Member{
					{Address: cfg.Address, Epoch: 1, Roles: roles(cfg), State: store.Serving, Live: true},
					{Address: peer, Epoch: 1, Roles: []string{ring.AuditorRole}, State: store.Serving, Live: true},
				},
				left: make(chan struct{}),
			}
			cfg.ringStore = ringStore
			leave := make(chan struct{})
			cfg.Leave = leave

			var gotRC auditor.Config
			var gotTC auditor.TickerConfig
			var gotPC auditor.PendingConfig
			wired := make(chan struct{})
			savedRuntime, savedTicker, savedPending := newRuntime, newTicker, newPending
			defer func() {
				newRuntime, newTicker, newPending = savedRuntime, savedTicker, savedPending
			}()
			newRuntime = func(c auditor.Config) (*auditor.Runtime, error) {
				gotRC = c
				return savedRuntime(c)
			}
			newTicker = func(c auditor.TickerConfig) (*auditor.Ticker, error) {
				gotTC = c
				return savedTicker(c)
			}
			newPending = func(c auditor.PendingConfig) (*auditor.Pending, error) {
				gotPC = c
				close(wired)
				return savedPending(c)
			}

			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			go func() { done <- Run(ctx, cfg, Clients{Spanner: shared, PubSub: ps}) }()
			select {
			case <-wired:
			case err := <-done:
				t.Fatalf("Run ended before auditor wired: %v", err)
			}
			close(leave)
			select {
			case <-ringStore.left:
			case err := <-done:
				t.Fatalf("Run ended before leaving state written: %v", err)
			}
			cancel()
			if err := <-done; err != nil {
				t.Fatalf("Run returned %v", err)
			}

			ringStore.mu.Lock()
			reads := ringStore.reads
			lastState := ringStore.lastState
			ringStore.mu.Unlock()
			if reads != 1 {
				t.Fatalf("Members read %d times, want 1 (one shared watcher)", reads)
			}
			if lastState != store.Leaving {
				t.Fatalf("after stop, last ring state = %q, want %q", lastState, store.Leaving)
			}
			if gotRC.RetireRank == nil || gotTC.Rank == nil || gotPC.Rank == nil {
				t.Fatalf("Rank not wired: retire=%v ticker=%v pending=%v",
					gotRC.RetireRank != nil, gotTC.Rank != nil, gotPC.Rank != nil)
			}
			if gotTC.Skew != cfg.Store.Skew {
				t.Fatalf("ticker Skew = %v, want %v", gotTC.Skew, cfg.Store.Skew)
			}
			v := ring.View{Members: ringStore.members}
			var ownLease, peerLease string
			for i := 0; ownLease == "" || peerLease == ""; i++ {
				id := fmt.Sprintf("lease-%d", i)
				r, _ := v.Rank(ring.AuditorRole, cfg.Address, id)
				if r == 0 && ownLease == "" {
					ownLease = id
				}
				if r == 1 && peerLease == "" {
					peerLease = id
				}
			}
			for name, fn := range map[string]func(string) (int, int){
				"retire":  gotRC.RetireRank,
				"ticker":  gotTC.Rank,
				"pending": gotPC.Rank,
			} {
				if r, of := fn(ownLease); r != 0 || of != 2 {
					t.Fatalf("%s Rank(ownLease) = (%d, %d), want (0, 2)", name, r, of)
				}
				if r, of := fn(peerLease); r != 1 || of != 2 {
					t.Fatalf("%s Rank(peerLease) = (%d, %d), want (1, 2)", name, r, of)
				}
			}
		})
	}

	t.Run("auditor_alone_marks_leaving_on_stop", func(t *testing.T) {
		endsWithinAMinute(t)
		ps := pubSub(t)
		cfg := Defaults()
		cfg.Admission, cfg.Auditor = false, true
		cfg.Address, cfg.Region, cfg.Key = "auditor-stop:1", "us-central1", key
		cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
		cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
			"projects/spike/subscriptions/stager"
		cfg.CompareRecords = false
		cfg.Ring, cfg.Switch = time.Hour, time.Hour
		cfg.Ticker.Every, cfg.Pending.Every, cfg.Runtime.CommitEvery = time.Hour, time.Hour, time.Hour
		cfg.Alert = func(string, string) {}
		cfg = cfg.agreed()
		ringStore := &countingRing{
			members: []store.Member{{Address: cfg.Address, Epoch: 1, Roles: roles(cfg), State: store.Serving, Live: true}},
		}
		cfg.ringStore = ringStore
		s, err := store.New(shared, cfg.Store)
		if err != nil {
			t.Fatal(err)
		}
		settle, err := settlelog.OpenLog(ps, cfg.SettleTopic, cfg.settle())
		if err != nil {
			t.Fatal(err)
		}
		defer settle.Stop()
		records, err := settlelog.OpenRecords(ps, cfg.RecordTopic, cfg.publish())
		if err != nil {
			t.Fatal(err)
		}
		defer records.Stop()
		ctx, cancel := context.WithCancel(context.Background())
		armed := make(chan (<-chan struct{}), 1)
		done := make(chan error, 1)
		go func() {
			done <- lifecycle(ctx, func(p *parts) {
				armed <- p.armed
				p.start(ctx, cfg, Clients{Spanner: shared, PubSub: ps}, s, settle, records)
			})
		}()
		select {
		case ch := <-armed:
			<-ch
		case err := <-done:
			t.Fatalf("lifecycle ended before armed: %v", err)
		}
		cancel()
		if err := <-done; err != nil {
			t.Fatalf("lifecycle returned %v", err)
		}
		ringStore.mu.Lock()
		lastState := ringStore.lastState
		ringStore.mu.Unlock()
		if lastState != store.Leaving {
			t.Fatalf("after stop, last ring state = %q, want %q", lastState, store.Leaving)
		}
	})
}

// TestCheckPendingWorkersBounds checks that CheckPending and valid accept 1 to
// MaxPendingWorkers (64), including Defaults().Pending.Workers, and refuse 0,
// negative counts and counts above 64.
func TestCheckPendingWorkersBounds(t *testing.T) {
	base := func() Config {
		cfg := Defaults()
		cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
		cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
		return cfg
	}
	for _, tc := range []struct {
		workers int
		ok      bool
	}{
		{-1, false},
		{0, false},
		{1, true},
		{auditor.DefaultPendingWorkers, true},
		{MaxPendingWorkers, true},
		{MaxPendingWorkers + 1, false},
	} {
		cfg := base()
		cfg.Pending.Workers = tc.workers
		checkErr := CheckPending(cfg)
		validErr := cfg.valid()
		if (checkErr == nil) != tc.ok || (validErr == nil) != tc.ok {
			t.Fatalf("workers=%d: CheckPending=%v valid=%v, want ok=%v", tc.workers, checkErr, validErr, tc.ok)
		}
	}
}
