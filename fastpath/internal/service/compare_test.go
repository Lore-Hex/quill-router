package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/spanner"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func TestTheRecordComparersDefaults(t *testing.T) {
	cfg := Defaults()
	if !cfg.CompareRecords {
		t.Fatal("the defaults do not run the record comparer")
	}
	want := auditor.CompareConfig{
		Window:    10 * time.Minute,
		Delay:     10 * time.Minute,
		Check:     time.Minute,
		Lookback:  time.Hour,
		PageSize:  100,
		BatchSize: 100,
		Rate:      200,
		Deadline:  auditor.StoreDeadline,
	}
	if !reflect.DeepEqual(cfg.Compare, want) {
		t.Fatalf("the record comparer's defaults %+v, want %+v", cfg.Compare, want)
	}
	cfg.Address, cfg.Region = "127.0.0.1:1", "us-central1"
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor",
		"projects/spike/subscriptions/stager"
	cfg.Auditor = true
	if err := cfg.valid(); err != nil {
		t.Fatalf("an auditor member alone, which runs no comparer: %v", err)
	}
	cfg.Admission, cfg.Key = true, key
	if err := cfg.valid(); err != nil {
		t.Fatalf("a record comparer on an admission node: %v", err)
	}
	// The address is 127.0.0.1's: a node outside its region's range does not run.
	cfg.RegionRange = netip.MustParsePrefix("127.0.0.0/8")
	if err := cfg.valid(); err != nil {
		t.Fatalf("a node in its region's range: %v", err)
	}
	cfg.RegionRange = netip.MustParsePrefix("10.128.0.0/20")
	if err := cfg.valid(); err == nil || !strings.Contains(err.Error(), "is not in region us-central1's range") {
		t.Fatalf("a node outside its region's range: %v", err)
	}
}

// aloneRing is a ring of one node, which serves however late its heartbeats.
type aloneRing struct {
	stallingRing
	address string
}

func (r *aloneRing) Members(context.Context) ([]store.Member, time.Time, error) {
	return []store.Member{{Address: r.address, Epoch: 1, Roles: []string{ring.OwnerRole}, State: store.Serving, Live: true}},
		time.Now(), nil
}

// TestANodeGivenItsRegionsRangeSeesItsMembersAlone: the view that the node
// goes by has them alone, whole and whatever their role and state. With no
// range it has every member, whatever its name, as before the setting.
func TestANodeGivenItsRegionsRangeSeesItsMembersAlone(t *testing.T) {
	member := func(address, state string, live bool, roles ...string) store.Member {
		return store.Member{Address: address, Epoch: 7, Roles: roles, State: state, Live: live}
	}
	first := []store.Member{
		member("10.128.0.35:8080", store.Serving, true, ring.OwnerRole),
		member("10.128.0.36:8080", store.Serving, true, ring.AuditorRole),
		member("10.128.0.37:8080", store.Withdrawn, true, ring.OwnerRole, ring.AuditorRole),
		member("10.128.0.38:8080", store.Leaving, false, ring.OwnerRole),
	}
	second := []store.Member{member("10.142.0.35:8080", store.Serving, true, ring.OwnerRole)}
	all := append(slices.Concat(first, second), member("auditor-1", store.Serving, true, ring.AuditorRole))
	for _, tc := range []struct {
		within string
		want   []store.Member
	}{{"", all}, {"10.128.0.0/20", first}, {"10.142.0.0/20", second}, {"10.150.0.0/20", nil}} {
		bubble.Test(t, func(t *testing.T) {
			cfg := Defaults()
			cfg.ringStore = fixedRing{members: all}
			if err := cfg.RegionRange.UnmarshalText([]byte(tc.within)); err != nil {
				t.Fatal(err)
			}
			w, err := (&parts{ctx: context.Background()}).watchMembers(cfg, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer w.Stop()
			if view, _ := w.View(); !reflect.DeepEqual(view.Members, tc.want) {
				t.Errorf("within %q: %+v, want %+v", tc.within, view.Members, tc.want)
			}
		})
	}
}

// TestTheRangeIsOnTheProcesssOwnStore: a process that no test gives a ring
// reads its members from its store, through the range when it has one.
func TestTheRangeIsOnTheProcesssOwnStore(t *testing.T) {
	s, within := new(store.Store), netip.MustParsePrefix("10.128.0.0/20")
	if got := (Config{}).membership(s); got != ring.Membership(s) {
		t.Errorf("with no range: %#v, want the store", got)
	}
	if got, want := (Config{RegionRange: within}).membership(s), (ring.Cell{Membership: s, Range: within}); got != ring.Membership(want) {
		t.Errorf("with a range: %#v, want %#v", got, want)
	}
	// One that is no range, which the command line refuses, is not taken for none.
	cfg := Config{Region: "us-central1", Address: "10.128.0.35:8080", RegionRange: netip.PrefixFrom(within.Addr(), 33)}
	if _, own := cfg.membership(s).(ring.Cell); !own || CheckRange(cfg) == nil {
		t.Errorf("with 33 bits: %#v, %v; want it refused, and no member seen", cfg.membership(s), CheckRange(cfg))
	}
}

// TestAnOwnerOutsideTheRangeIsElsewhere: to the front door that the node runs.
func TestAnOwnerOutsideTheRangeIsElsewhere(t *testing.T) {
	cfg := Config{Address: "10.128.0.35:8080", FrontDoor: Defaults().FrontDoor}
	if fc := cfg.frontDoor(); fc.Elsewhere != nil || fc.Self != cfg.Address || fc.OwnerWait != Defaults().FrontDoor.OwnerWait {
		t.Errorf("with no range: %+v, want no owner elsewhere", fc)
	}
	cfg.RegionRange = netip.MustParsePrefix("10.128.0.0/20")
	elsewhere := cfg.frontDoor().Elsewhere
	for owner, want := range map[string]bool{cfg.Address: false, "10.128.0.36:8080": false, "10.142.0.35:8080": true} {
		if got := elsewhere(owner); got != want {
			t.Errorf("%s is elsewhere: %v, want %v", owner, got, want)
		}
	}
}

// lostTopic is a topic of the node's that takes its records or not.
type lostTopic struct{ lost error }

func (l *lostTopic) Watch(func())                {}
func (l *lostTopic) Lost() error                 { return l.lost }
func (l *lostTopic) Probe(context.Context) error { return nil }

// TestOnlyANodeWithARangeGoesByItsTopics: with the range the node does not
// serve the balancer while its front door is withdrawn, for either topic.
// Without it, neither the front door nor the health check asks them.
func TestOnlyANodeWithARangeGoesByItsTopics(t *testing.T) {
	for _, within := range []string{"", "10.128.0.0/20"} {
		cfg := Defaults()
		cfg.Address = "10.128.0.35:8080"
		if err := cfg.RegionRange.UnmarshalText([]byte(within)); err != nil {
			t.Fatal(err)
		}
		settle, records := &lostTopic{}, &lostTopic{}
		fc := cfg.frontDoor(settle, records)
		fc.Enabled, fc.Shards = func(string) bool { return true }, func(string) int64 { return 1 }
		fc.Owners, fc.Store, fc.Records = struct{ frontdoor.Owners }{}, struct{ frontdoor.Store }{}, struct{ frontdoor.RecordLog }{}
		fc.Members, fc.Peers, fc.Node = struct{ frontdoor.Members }{}, struct{ frontdoor.Peers }{}, struct{ frontdoor.States }{}
		fc.Key, fc.HoldLife = make([]byte, frontdoor.MinKeySize), time.Hour
		p := &parts{ctx: context.Background()}
		door, err := p.openDoor(cfg, fc)
		if err != nil {
			t.Fatal(err)
		}
		for _, topic := range []*lostTopic{settle, records} {
			if door.Withdrawn() || !p.serving() {
				t.Errorf("within %q: withdrawn %v, serving %v, with both topics", within, door.Withdrawn(), p.serving())
			}
			topic.lost = context.DeadlineExceeded
			if ranged := within != ""; door.Withdrawn() != ranged || p.serving() == ranged {
				t.Errorf("within %q, a topic lost: withdrawn %v, serving %v", within, door.Withdrawn(), p.serving())
			}
			topic.lost = nil
		}
		if ranged := within != ""; (p.door.Load() == door) != ranged {
			t.Errorf("within %q: the health check goes by the front door %v", within, !ranged)
		}
	}
}

// TestANodeThatCannotPublishLeavesTheBalancer: a whole node with a range, for
// each of its topics. Its calls to one are refused, its health check fails once
// two leases' or two requests' were, and it serves again by its probe alone:
// the topic answers nothing else until the node has.
func TestANodeThatCannotPublishLeavesTheBalancer(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	for _, name := range []string{"settle-log", "records"} {
		t.Run(name, func(t *testing.T) {
			var refused, probes atomic.Bool // the topic refuses all; it takes a probe
			serves := make(chan struct{})   // the node serves again, so the topic takes every call
			taken := sync.OnceFunc(func() { close(serves) })
			ps, _ := fakePubSub(t, grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string, req, reply any,
				cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				if p, ok := req.(*pubsubpb.PublishRequest); ok && refused.Load() && p.Topic == "projects/spike/topics/"+name {
					if !probes.Load() {
						return status.Error(codes.PermissionDenied, "refused")
					}
					if p.Messages[0].Attributes[settlelog.ProbeAttr] == "" {
						<-serves
					}
				}
				return invoker(ctx, method, req, reply, cc, opts...)
			}))
			ln, edgeLn := listen(t), listen(t)
			cfg := config(ln)
			cfg.Auditor, cfg.RegionRange, cfg.FrontDoor.ProbeEvery = false, netip.MustParsePrefix("127.0.0.0/8"), 50*time.Millisecond
			cfg.Edge = EdgeConfig{Address: edgeLn.Addr().String(), Listener: edgeLn, Upstream: "http://python.invalid", Token: "token-1"}
			start(t, cfg, Clients{Spanner: shared, PubSub: ps})
			t.Cleanup(taken) // before the node stops, which waits for its calls
			client := &http.Client{Timeout: 10 * time.Second}
			gw := frontdoor.Gateway{Client: client, Base: "http://" + ln.Addr().String()}
			var sealed []string
			for range 2 {
				s, _ := admitted(t, gw, ownedBy(t, shared, ln), "r1", ln)
				sealed = append(sealed, s)
			}
			healthy := func() bool {
				resp, err := client.Get("http://" + edgeLn.Addr().String() + "/internal/gateway/edge/health")
				if err != nil {
					t.Fatal(err)
				}
				_, err = io.Copy(io.Discard, resp.Body) // so the next asks on the same connection
				if resp.Body.Close(); err != nil {
					t.Fatal(err)
				}
				return resp.StatusCode == http.StatusOK
			}
			if !healthy() {
				t.Fatal("the node does not serve before its topic refuses it")
			}
			refused.Store(true)
			eventually(t, time.Minute, "the health check failing", func() (bool, error) {
				for _, s := range sealed {
					_, _ = gw.Settle(ctx, frontdoor.SettleOf{Envelope: s, Charge: 30,
						Full: []byte(`{"request":"r1","charge":30}`), Money: []byte(`{"cost":30}`)})
				}
				return !healthy(), nil
			})
			probes.Store(true)
			eventually(t, time.Minute, "the node serving again", func() (bool, error) { return healthy(), nil })
		})
	}
}

func TestAnAdmissionNodeWithRecordCompareAlertsMissingRecord(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("rcmp")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	ws := storetest.UniqueID("ws")
	lease := store.NewLeaseID()
	// The comparer's clock stands still, at a time when the window of the pack
	// is the newest that is ready.
	at := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	packBody := []byte(`{"v":1,"winners":[{"a":"gwa-missing-rec","kind":"settle","charge":10,"record_id":"o1","work":{"v":1}}]}`)
	muts := []*spanner.Mutation{
		spanner.InsertMap("tr_lease", map[string]any{
			"workspace_id": ws, "lease_id": lease, "region": "us-central1", "workspace_shard": int64(0),
			"owner_node": "node-a", "owner_epoch": int64(1), "state": "open", "granted": int64(100),
			"allocation": int64(100), "expiry": time.Now().Add(time.Hour), "key_status_version": int64(0),
		}),
		spanner.InsertMap("tr_lease_winners", map[string]any{
			"workspace_id": ws, "lease_id": lease, "commit_version": int64(1),
			"pack": packBody, "winner_count": int64(1), "work_done_at": at.Add(-15 * time.Minute),
		}),
	}
	if _, err := db.Apply(ctx, muts); err != nil {
		t.Fatal(err)
	}
	out := &lines{}
	saved := alertOutput
	alertOutput = out
	t.Cleanup(func() { alertOutput = saved })
	ps, _ := fakePubSub(t)
	cfg := config(listen(t))
	cfg.Alert, cfg.CompareRecords = nil, true
	cfg.Compare.Clock = func() time.Time { return at }
	// How busy the machine is decides nothing: the key is this node's from the
	// first, and a check that comes to nothing is made again at once.
	cfg.ringStore = &aloneRing{address: cfg.Address}
	cfg.Compare.Check, cfg.Compare.Deadline = time.Millisecond, time.Hour
	start(t, cfg, Clients{Spanner: db, PubSub: ps})
	var line string
	eventually(t, time.Minute, "the record compare alert written", func() (bool, error) {
		for _, l := range strings.Split(out.String(), "\n") {
			if strings.Contains(l, "record_compare_diff") {
				line = l
				return true, nil
			}
		}
		return false, nil
	})
	body, found := strings.CutPrefix(line, "<3>")
	if !found {
		t.Fatalf("missing err priority prefix: %q", line)
	}
	var got map[string]any
	want := map[string]any{
		"message":                       "fastpath alert: " + auditor.AlertRecordCompareDiff,
		"subject":                       "gwa-missing-rec record_missing diff=winner.work",
		"logging.googleapis.com/labels": map[string]any{"fastpath_alert": "record_compare_diff"},
	}
	if err := json.Unmarshal([]byte(body), &got); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("alert line %q: err=%v, want %v", line, err, want)
	}
}

// The comparer ties a row to its winner by the envelope the row carries, which
// any key the node takes may have sealed.
func TestOpenHoldOpensWhatTheNodesKeysSealed(t *testing.T) {
	old, stranger := bytes.Repeat([]byte{7}, frontdoor.MinKeySize), bytes.Repeat([]byte{8}, frontdoor.MinKeySize)
	cfg := Config{Key: key, AcceptKeys: [][]byte{old}}
	want := auditor.SealedHold{Auth: "lease-auth", Lease: store.LeaseRef{Workspace: "ws", LeaseID: "l-1"},
		Estimate: 640, Stream: true, EndOfLife: time.Date(2026, 10, 14, 14, 0, 0, 123456789, time.UTC), Admission: strings.Repeat("ad", 32)}
	for name, tc := range map[string]struct {
		by   []byte
		want bool
	}{"its_own": {key, true}, "one_it_accepts": {old, true}, "another": {stranger, false}} {
		sealed, err := frontdoor.Seal(tc.by, frontdoor.Envelope{Auth: "lease-auth", Workspace: "ws", Lease: "l-1", Owner: "node-a",
			Estimate: 640, Stream: true, EndOfLife: want.EndOfLife, Admission: want.Admission})
		if err != nil {
			t.Fatal(err)
		}
		if hold, ok := cfg.openHold(sealed); ok != tc.want || ok && hold != want {
			t.Errorf("%s: %+v, %t", name, hold, ok)
		}
	}
}

func TestSettlesRowsArePythonsByDefault(t *testing.T) {
	cfg := Defaults()
	if cfg.WriteSettles || cfg.Pending.Settles != nil {
		t.Fatal("the defaults write settles' rows")
	}
	cfg.Address, cfg.Region = "127.0.0.1:1", "us-central1"
	cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
	cfg.Admission, cfg.Key, cfg.WriteSettles = true, key, true
	refused := func(which string) {
		t.Helper()
		if err := cfg.valid(); err == nil || !strings.Contains(err.Error(), "settles' rows are written by an auditor member") {
			t.Errorf("%s: %v", which, err)
		}
	}
	refused("on an admission node alone")
	cfg.Auditor = true
	cfg.SettleSubscription, cfg.RecordSubscription = "projects/spike/subscriptions/auditor", "projects/spike/subscriptions/stager"
	if err := cfg.valid(); err != nil {
		t.Errorf("on an auditor member: %v", err)
	}
	cfg.Admission, cfg.Key = false, nil
	refused("on an auditor member with no key")
}

// An auditor member with WriteSettles writes a marked settle's rows with its
// pending work, or keeps it and tells a person, as here, of one whose
// authorization is gone; without, it leaves the settle alone.
func TestAnAuditorMemberWritesSettlesWhenAsked(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	for _, writes := range []bool{false, true} {
		t.Run(fmt.Sprintf("writes=%v", writes), func(t *testing.T) {
			ctx := context.Background()
			db, err := emulator.Database(ctx, storetest.UniqueID("wset")[:20], nil)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(db.Close)
			ref := store.LeaseRef{Workspace: storetest.UniqueID("ws"), LeaseID: store.NewLeaseID()}
			body := []byte(`{"boot":"Ym9vdA==","v":1,"authorization_id":"gwa-gone"}`)
			digest := sha256.Sum256(body)
			pack, err := json.Marshal(map[string]any{"v": 1, "winners": []map[string]any{{"a": "lease-auth", "kind": "settle",
				"charge": 10, "record_id": "o1", "work": auditor.Work{V: 1, Estimate: 10, Digest: digest[:]}}}})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := db.Apply(ctx, []*spanner.Mutation{
				spanner.InsertMap("tr_lease", map[string]any{"workspace_id": ref.Workspace, "lease_id": ref.LeaseID, "region": "us-central1",
					"workspace_shard": int64(0), "owner_node": "node-a", "owner_epoch": int64(1), "state": "open", "granted": int64(100),
					"allocation": int64(100), "expiry": time.Now().Add(time.Hour), "key_status_version": int64(0)}),
				spanner.InsertMap("tr_lease_staged", map[string]any{"authorization_id": "lease-auth", "record_digest": digest[:],
					"workspace_id": ref.Workspace, "lease_id": ref.LeaseID, "body": body, "message_id": "m1",
					"publish_time": time.Now()}),
				spanner.InsertMap("tr_lease_winners", map[string]any{"workspace_id": ref.Workspace, "lease_id": ref.LeaseID,
					"commit_version": int64(1), "pack": pack, "winner_count": int64(1)}),
			}); err != nil {
				t.Fatal(err)
			}
			ps, _ := fakePubSub(t)
			cfg := config(listen(t))
			cfg.WriteSettles = writes
			start(t, cfg, Clients{Spanner: db, PubSub: ps})
			eventually(t, time.Minute, "the pack's work done", func() (bool, error) {
				row, err := db.Single().ReadRow(ctx, "tr_lease_winners", spanner.Key{ref.Workspace, ref.LeaseID, int64(1)}, []string{"work_done_at"})
				if err != nil {
					return false, err
				}
				var at spanner.NullTime
				err = row.Columns(&at)
				return at.Valid, err
			})
			var kept []string
			if err := db.Single().Read(ctx, "tr_lease_quarantine", spanner.AllKeys(), []string{"reason"}).Do(func(row *spanner.Row) error {
				var reason string
				err := row.Columns(&reason)
				kept = append(kept, reason)
				return err
			}); err != nil {
				t.Fatal(err)
			}
			if want := map[bool][]string{true: {store.QuarantineRowMissing}}[writes]; !slices.Equal(kept, want) {
				t.Errorf("settles kept for %v, want %v", kept, want)
			}
		})
	}
}

// TestANodeWithARangeReadsWhatItPublishes: a node with a range starts only when
// Pub/Sub says that each of its subscriptions reads the topic it publishes to.
// One without a range, or that reads neither, does not ask.
func TestANodeWithARangeReadsWhatItPublishes(t *testing.T) {
	const topics, subs = "projects/spike/topics/", "projects/spike/subscriptions/"
	asked := errors.New("past the subscriptions")
	for _, tc := range []struct {
		name          string
		auditor       string // what the settle log's subscription reads
		stager        string
		refuse        codes.Code
		within        string
		reads         bool
		want          string // what Run ends with; empty is asked's
		subscriptions int32
	}{
		{"its own", "settle-log", "records", 0, "127.0.0.0/8", true, "", 2},
		{"another settle log", "settle-log-us-east4", "records", 0, "127.0.0.0/8", true,
			subs + "a reads " + topics + "settle-log-us-east4, not " + topics + "settle-log", 2},
		{"another record topic", "settle-log", "records-us-east4", 0, "127.0.0.0/8", true,
			subs + "s reads " + topics + "records-us-east4, not " + topics + "records", 2},
		{"each other's", "records", "settle-log", 0, "127.0.0.0/8", true, "a reads " + topics + "records, not", 2},
		{"no answer", "settle-log", "records", codes.PermissionDenied, "127.0.0.0/8", true, "what " + subs + "a reads: ", 2},
		{"no range", "settle-log-us-east4", "records-us-east4", 0, "", true, "", 0},
		{"no auditor", "settle-log-us-east4", "records-us-east4", 0, "127.0.0.0/8", false, "", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var got atomic.Int32
			ps, _ := fakePubSub(t, grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string, req, reply any,
				cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				if _, ok := req.(*pubsubpb.GetSubscriptionRequest); ok {
					got.Add(1)
					if tc.refuse != 0 {
						return status.Error(tc.refuse, "refused")
					}
				}
				return invoker(ctx, method, req, reply, cc, opts...)
			}))
			for _, topic := range []string{"settle-log-us-east4", "records-us-east4"} {
				if _, err := ps.TopicAdminClient.CreateTopic(t.Context(), &pubsubpb.Topic{Name: topics + topic}); err != nil {
					t.Fatal(err)
				}
			}
			for name, topic := range map[string]string{"a": tc.auditor, "s": tc.stager} {
				if _, err := ps.SubscriptionAdminClient.CreateSubscription(t.Context(), &pubsubpb.Subscription{
					Name: subs + name, Topic: topics + topic, AckDeadlineSeconds: 10}); err != nil {
					t.Fatal(err)
				}
			}
			cfg := config(listen(t))
			cfg.Auditor, cfg.SettleSubscription, cfg.RecordSubscription = tc.reads, subs+"a", subs+"s"
			if err := cfg.RegionRange.UnmarshalText([]byte(tc.within)); err != nil {
				t.Fatal(err)
			}
			cfg.warm = func() error { return asked }
			err := Run(t.Context(), cfg, Clients{Spanner: &spanner.Client{}, PubSub: ps})
			if tc.want == "" && !errors.Is(err, asked) || tc.want != "" && (errors.Is(err, asked) || err == nil || !strings.Contains(err.Error(), tc.want)) {
				t.Errorf("Run: %v, want %q", err, tc.want)
			}
			if got.Load() != tc.subscriptions {
				t.Errorf("Pub/Sub was asked %d times, want %d", got.Load(), tc.subscriptions)
			}
		})
	}
}
