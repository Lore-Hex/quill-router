package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"net"
	"net/http"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/loadgen"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheDefaultsCarryTheStreamReapFloor: a node's owner reaps a stream's
// hold no sooner than the control plane's figures for the same stream, the
// reservation's 2 h and a heartbeat's 300 s renewal, plus the store's skew
// allowance (docs/design/fast-admission-streams.md section 4.6 item 4), and
// from increment 2b writes the floor into its records, so the auditor that
// drains a lease honours it too. This release is pinned only once every
// member runs increment 2's, which reads the field
// (docs/runbooks/fastpath-deploy.md, "A record field the auditors must read
// first").
func TestTheDefaultsCarryTheStreamReapFloor(t *testing.T) {
	c := Defaults()
	want := owner.StreamReap{AfterAdmission: 2 * time.Hour, AfterHeartbeat: 300 * time.Second}
	if c.Owner.StreamReap != want {
		t.Fatalf("the defaults' floor %+v, want %+v", c.Owner.StreamReap, want)
	}
	if !c.Owner.RecordReapFloor {
		t.Fatal("increment 2b's defaults do not write the reap floor into the records")
	}
	if c.Store.Skew <= 0 {
		t.Fatalf("the store's skew allowance %v, which the floor carries", c.Store.Skew)
	}
}

// TestTheDefaultsRecordAStreamsCeiling: a node's owner runs a stream
// admitted with a ceiling to that ceiling and states it in the stream's
// records (docs/design/fast-admission-streams.md section 12.4, PR 3). This
// release is pinned only once every member runs PR 2's, which reads the
// field (docs/runbooks/fastpath-deploy.md, "A record field the auditors must
// read first").
func TestTheDefaultsRecordAStreamsCeiling(t *testing.T) {
	if !Defaults().Owner.RecordCeiling {
		t.Fatal("PR 3's defaults do not record a stream's ceiling")
	}
}

// TestTheDefaultsOnlyLogStarvedShards: a release closes no starved lease
// unless its node is told -starved-leases close
// (docs/design/billing-503-reduction-2026-11.md, option A): the default
// logs them, the shadow mode read before it is turned on.
func TestTheDefaultsOnlyLogStarvedShards(t *testing.T) {
	if got := Defaults().Owner.StarvedLeases; got != owner.StarvedLog {
		t.Fatalf("the defaults' starved leases: %q", got)
	}
}

// TestAStreamRunsPastItsHoldToItsCeiling (section 12.4, PR 3): one process
// with both roles and the defaults' owner, its gateway's requests over
// HTTP. Two streams are admitted with a hold of 40 and a ceiling of 100;
// each heartbeats a running charge of 70, past its hold, which is accepted,
// and one past its ceiling, which is refused. One settles 90; the other is
// abandoned, and its owner reaps it at 70. The auditor applies the records
// that carry the ceiling and books both, so the lease has consumed 160.
func TestAStreamRunsPastItsHoldToItsCeiling(t *testing.T) {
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
	// skew, short heartbeat deadlines, reap rounds every second, and no
	// stream reap floor, so the abandoned stream is reaped soon.
	cfg.Store.Grace, cfg.Owner.RenewEvery, cfg.Owner.HeartbeatEvery = 10*time.Second, time.Second, 2*time.Second
	cfg.Owner.StreamReap = owner.StreamReap{}
	start(t, cfg, Clients{Spanner: shared, PubSub: pubSub(t)})

	gw := frontdoor.Gateway{Client: &http.Client{Timeout: 10 * time.Second}, Base: "http://" + ln.Addr().String()}
	streamed := func(request string) (frontdoor.Envelope, string) {
		t.Helper()
		var got frontdoor.Authorized
		eventually(t, 20*time.Second, "an admission", func() (bool, error) {
			var err error
			got, err = gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: request, Estimate: 40,
				Stream: true, Boot: []byte("boot"), Ceiling: 100})
			return err == nil && got.Status == frontdoor.Admitted, nil
		})
		e, err := frontdoor.Open(key, got.Envelope)
		if err != nil {
			t.Fatal(err)
		}
		for seq, c := range []struct {
			running int64
			want    frontdoor.Status
		}{{70, frontdoor.Accepted}, {101, frontdoor.Rejected}} {
			hash := sha256.Sum256([]byte(request + "/" + strconv.Itoa(seq+1)))
			hb := frontdoor.HeartbeatOf{Envelope: got.Envelope, GatewaySeq: int64(seq + 1), Hash: hash[:],
				Usage: int64(10 * (seq + 1)), Running: c.running, EchoGranted: seq > 0}
			if seq == 0 {
				hb.Basis = []byte(`{"request":"` + request + `","boot":"boot"}`)
			}
			answer, err := gw.Heartbeat(ctx, hb)
			if err != nil || answer.Status != c.want {
				t.Fatalf("%s: a running charge of %d against a hold of 40 and a ceiling of 100: %+v %v, want %s",
					request, c.running, answer, err, c.want)
			}
		}
		return e, got.Envelope
	}
	settled, sealed := streamed("r1")
	reaped, _ := streamed("r2")
	if settled.Lease != reaped.Lease {
		t.Fatalf("the streams are on leases %s and %s", settled.Lease, reaped.Lease)
	}
	got, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: sealed, Charge: 90,
		Full: []byte(`{"request":"r1","boot":"boot","charge":90}`), Money: []byte(`{"cost":90}`)})
	if err != nil || got.Status != frontdoor.Won || got.Charge != 90 {
		t.Fatalf("the settle: %+v %v", got, err)
	}

	s, err := store.New(shared, cfg.Store)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		e       frontdoor.Envelope
		outcome string
		cost    int64
	}{{settled, "settled", 90}, {reaped, "reaped_snapshot", 70}} {
		eventually(t, time.Minute, c.outcome+" booked", func() (bool, error) {
			d, err := s.Disposition(ctx, c.e.Auth)
			return err == nil && d.Outcome == c.outcome && d.Cost.Valid && d.Cost.Int64 == c.cost, err
		})
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: settled.Lease}
	eventually(t, 30*time.Second, "the lease's books", func() (bool, error) {
		lease, _, err := s.ReadLease(ctx, ref)
		return err == nil && lease.Consumed == 160, err
	})

	// The load generator plays streams past their hold against the node:
	// each a hold of 40 and a ceiling of 100, heartbeating 40 and then 80 of
	// its bill of 80, every heartbeat accepted and every settle won.
	rep, err := loadgen.Run(ctx, loadgen.Config{Gateways: []loadgen.Gateway{gw}, Rate: 20,
		Duration: 250 * time.Millisecond, MaxInFlight: 10, Workspaces: []string{ws},
		Mix: loadgen.Mix{StreamShare: 1, Heartbeats: []loadgen.Weight{{Value: 2, Weight: 1}},
			Estimates: []loadgen.Weight{{Value: 40, Weight: 1}}, BillPermill: []loadgen.Weight{{Value: 2000, Weight: 1}}},
		HeartbeatEvery: 100 * time.Millisecond, EchoGranted: true, CeilingPermill: 2500, HeartbeatWait: 5 * time.Second,
		Boot: []byte("boot"), Enclaves: 1, RetryQueue: 16, RetryDelays: []time.Duration{0}, CallWait: 10 * time.Second,
		Seed: 1})
	if err != nil {
		t.Fatal(err)
	}
	if n := rep.Started; n == 0 || rep.Outcomes["authorize admitted"] != n || rep.Outcomes["heartbeat accepted"] != 2*n ||
		rep.Outcomes["stream complete"] != n || rep.Outcomes["settle won"] != n {
		t.Fatalf("the load generator's streams past their hold: %+v", rep)
	}
}

// TestTheOwnerTakesTheStoresSkewAllowance: the owner the service builds
// reads the store's skew allowance, the one its reap floor adds, as it
// reads the grace the floor's cap uses.
func TestTheOwnerTakesTheStoresSkewAllowance(t *testing.T) {
	c := Defaults()
	c.Store.Skew = 7 * time.Second
	c.Store.Grace = 3 * time.Minute
	c = c.agreed()
	if c.Owner.Skew != c.Store.Skew || c.Owner.Grace != c.Store.Grace {
		t.Fatalf("the owner's skew %v and grace %v, the store's %v and %v", c.Owner.Skew, c.Owner.Grace,
			c.Store.Skew, c.Store.Grace)
	}
}

// TestAReapAnswersWithTheHeartbeatItChargedAt: two nodes with a release's
// defaults, and the auditor, over HTTP. Four streams heartbeat and are
// abandoned: two are reaped by their owner, which answers a late settle with
// the last heartbeat's counts, endpoint and charge; two outlive their owner,
// which hands them off, and the auditor reaps them, as it does a fifth that
// never sent a heartbeat, at nothing. Every later answer, from the lease's winners and then
// from the records that outlast it, says the same of each.
func TestAReapAnswersWithTheHeartbeatItChargedAt(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("snapshot"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	ps, log := fakePubSub(t)
	a, b := listen(t), listen(t)
	// Nothing here is a matter of how fast the machine is. Every time that a
	// part waits for another, and every life of a lease, a hold or a heartbeat,
	// is far longer than the test takes; and what is to end by its time ends
	// once the test moves the clock that tells it: b's, for a stream that b
	// reaps, and the auditor's, for what b leaves behind.
	const far = time.Hour
	var ahead atomic.Int64
	bsClock := func() time.Time { return time.Now().Add(time.Duration(ahead.Load())) }
	configured := func(ln net.Listener) Config {
		cfg := config(ln)
		cfg.Owner.StreamReap = owner.StreamReap{}
		cfg.Store.LiveFor, cfg.Store.PublishDeadline, cfg.Store.Grace = far, far, 2*far
		// What b hands over as it stops is all that says the silent one is there.
		cfg.HandOff = far
		cfg.Store.Window, cfg.Store.MaxLife = 24*far, 24*far
		cfg.Owner.HeartbeatEvery, cfg.Owner.AnswerWait = far, far
		cfg.FrontDoor.OwnerWait, cfg.FrontDoor.PeerWait, cfg.FrontDoor.PublishWait, cfg.FrontDoor.PublishMax = far, far, far, far
		cfg.FrontDoor.AppendWithin, cfg.FrontDoor.AnswerWithin = far, 5*far
		cfg.Owner.TopUps.IdleAfter, cfg.Owner.TopUps.MaxLife = 24*far, 24*far
		cfg.Owner.RenewEvery, cfg.Runtime.CommitEvery, cfg.Ticker.Every, cfg.Pending.Every = 200*time.Millisecond,
			200*time.Millisecond, 200*time.Millisecond, 200*time.Millisecond
		return cfg
	}
	stops := map[net.Listener]func(){}
	for _, ln := range []net.Listener{a, b} {
		cfg := configured(ln)
		cfg.Auditor = false
		if ln == b {
			cfg.ownerClock = bsClock
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	member := configured(a)
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	// Past the end of every lease of b's, and of every hold of them.
	member.auditorClock = func() time.Time { return bsClock().Add(72 * far) }
	s, err := store.New(db, member.Store)
	if err != nil {
		t.Fatal(err)
	}
	ws := ownedBy(t, db, b, a, b)
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: far}, Base: "http://" + a.Addr().String()}

	type stream struct {
		name, sealed string
		at           frontdoor.Envelope
		seq          int64
		last         *record.ReapSnapshot
		digest       []byte // of the full record its reap won with
	}
	counts := record.Counts{CacheCreationInputTokens: 1, CacheReadInputTokens: 2, InputTokens: 3, OutputTokens: 4,
		PriceTierInputTokens: 5, ReasoningTokens: 6}
	// streamed admits a stream at b and, if it has a last heartbeat, sends one
	// before it, and then that one twice, as when its first answer is lost: to
	// b's own front door, or to a's, which sends them on to b.
	streamed := func(name string, to net.Listener, last *record.ReapSnapshot) *stream {
		t.Helper()
		x := &stream{name: name, last: last}
		eventually(t, 2*time.Minute, "an admission by b", func() (bool, error) {
			got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{Workspace: ws, Request: name, Estimate: 40, Stream: true,
				Boot: []byte("boot")})
			if err != nil || got.Status != frontdoor.Admitted {
				return false, nil
			}
			x.sealed = got.Envelope
			x.at, err = frontdoor.Open(key, got.Envelope)
			return err == nil && x.at.Owner == b.Addr().String(), err
		})
		if last == nil {
			return x
		}
		first := frontdoor.HeartbeatOf{Envelope: x.sealed, GatewaySeq: 1, Hash: make([]byte, sha256.Size),
			Basis: []byte("basis"), Counts: &record.Counts{}, Endpoint: last.Endpoint}
		second := frontdoor.HeartbeatOf{Envelope: x.sealed, GatewaySeq: 2, Hash: make([]byte, sha256.Size),
			Usage: last.Counts.InputTokens + last.Counts.OutputTokens, Running: last.Charge, EchoGranted: true,
			Counts: &last.Counts, Endpoint: last.Endpoint}
		door := frontdoor.Gateway{Client: gw.Client, Base: "http://" + to.Addr().String()}
		for i, hb := range []frontdoor.HeartbeatOf{first, second, second} {
			if got, err := door.Heartbeat(ctx, hb); err != nil || got.Status != frontdoor.Accepted {
				t.Fatalf("%s: heartbeat %d: %+v %v", name, i, got, err)
			}
		}
		for _, m := range log.Messages() {
			if r, err := record.Decode(m.Data); err == nil && r.Auth == x.at.Auth && r.Kind == record.Heartbeat {
				x.seq = max(x.seq, r.Seq)
			}
		}
		return x
	}
	settle := func(x *stream) frontdoor.TerminalAnswer {
		t.Helper()
		got, err := gw.Settle(ctx, frontdoor.SettleOf{Envelope: x.sealed, Charge: 35,
			Full: []byte(`{"charge":35}`), Money: []byte(`{"cost":35}`)})
		if err != nil {
			t.Fatalf("%s: a late settle: %v", x.name, err)
		}
		return got
	}
	streams := []*stream{
		streamed("the owner's", b, &record.ReapSnapshot{Counts: counts, Endpoint: strings.Repeat("<", record.MaxEndpoint), Charge: 25}),
		streamed("the owner's at nothing", a, &record.ReapSnapshot{Endpoint: "endpoint"}),
	}
	// No auditor runs yet, so it is b that reaps them, once the heartbeats'
	// time and the grace are up.
	ahead.Add(int64(4 * far))
	for _, x := range streams {
		// Its reap's record in the log names the digest.
		eventually(t, 2*time.Minute, x.name+" reaped by its owner", func() (bool, error) {
			for _, m := range log.Messages() {
				if r, err := record.Decode(m.Data); err == nil && r.Auth == x.at.Auth && r.Kind == record.Reap {
					x.digest = r.Digest
					return true, nil
				}
			}
			return false, nil
		})
		if len(x.digest) != record.DigestSize {
			t.Fatalf("%s: its reap's record names the digest %x", x.name, x.digest)
		}
		want := frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Reap, Charge: x.last.Charge,
			SnapshotSeq: &x.seq, Snapshot: x.last, Digest: x.digest}
		if got := settle(x); !reflect.DeepEqual(got, want) {
			t.Fatalf("%s: its owner answers a late settle\n%+v, want\n%+v", x.name, got, want)
		}
	}
	handedOff := []*stream{
		streamed("the auditor's", a, &record.ReapSnapshot{Counts: counts, Endpoint: strings.Repeat("<", record.MaxEndpoint), Charge: 25}),
		streamed("the auditor's at nothing", b, &record.ReapSnapshot{Endpoint: "endpoint"}),
		streamed("silent", a, nil),
	}
	// b's clock has not moved since, so it leaves them as they are, and the
	// auditor's first look is past the end of each.
	stops[b]()
	for _, m := range log.Messages() {
		if r, err := record.Decode(m.Data); err == nil && r.Kind == record.Reap &&
			slices.ContainsFunc(handedOff, func(x *stream) bool { return x.at.Auth == r.Auth }) {
			t.Fatalf("b reaped %s", r.Auth)
		}
	}
	stopAuditor := start(t, member, Clients{Spanner: db, PubSub: ps})
	for _, x := range handedOff {
		eventually(t, 2*time.Minute, x.name+" reaped", func() (bool, error) {
			d, err := s.Disposition(ctx, x.at.Auth)
			return err == nil && d.Outcome == "reaped_snapshot", err
		})
	}
	streams = append(streams, handedOff...)
	checkAnswers := func(from string) {
		t.Helper()
		for _, x := range streams {
			var charge int64
			if x.last != nil {
				charge = x.last.Charge
			}
			disposition, err := gw.Disposition(ctx, frontdoor.DispositionOf{Envelope: x.sealed})
			if want := (frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "reaped_snapshot", Cost: charge,
				CostKnown: true, SnapshotSeq: &x.seq, Snapshot: x.last, Digest: x.digest}); err != nil || !reflect.DeepEqual(disposition, want) {
				t.Errorf("%s: its disposition from the lease's %s\n%+v %v, want\n%+v", x.name, from, disposition, err, want)
			}
			if d, err := s.Disposition(ctx, x.at.Auth); err != nil || d.From != from {
				t.Errorf("%s: its disposition is from %q %v, want %q", x.name, d.From, err, from)
			}
		}
	}
	leases := map[string]bool{}
	for _, x := range streams {
		leases[x.at.Lease] = true
	}
	for lease := range leases {
		eventually(t, 2*time.Minute, "the lease closed and its records written", func() (bool, error) {
			row, err := db.Single().ReadRow(ctx, "tr_lease", spanner.Key{ws, lease}, []string{"state", "retire_at"})
			if err != nil {
				return false, err
			}
			var state string
			var retire spanner.NullTime
			err = row.Columns(&state, &retire)
			return err == nil && state == "closed" && retire.Valid, err
		})
	}
	// Every answer names the record that was written, byte for byte.
	for _, x := range streams {
		row, err := db.Single().ReadRow(ctx, "tr_lease_record", spanner.Key{x.at.Auth, "generation"}, []string{"body"})
		if err != nil {
			t.Fatalf("%s: its full record: %v", x.name, err)
		}
		var body []byte
		if err := row.Columns(&body); err != nil {
			t.Fatal(err)
		}
		written := sha256.Sum256(body)
		if x.digest != nil && !bytes.Equal(x.digest, written[:]) {
			t.Fatalf("%s: its reap named %x and the record written is %x", x.name, x.digest, written)
		}
		x.digest = written[:]
	}
	checkAnswers("winner")
	stopAuditor()
	for lease := range leases {
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.Delete("tr_lease", spanner.Key{ws, lease})}); err != nil {
			t.Fatal(err)
		}
	}
	checkAnswers("record")
	for _, x := range streams {
		want := frontdoor.TerminalAnswer{Status: frontdoor.Settled, Outcome: "reaped_snapshot", CostKnown: true,
			SnapshotSeq: &x.seq, Snapshot: x.last, Digest: x.digest}
		if x.last != nil {
			want.Cost = x.last.Charge
		}
		if got := settle(x); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: a settle once its lease is gone\n%+v, want\n%+v", x.name, got, want)
		}
	}
}

// TestNotStreamingHoldEndsUncharged: a non-streaming hold that is never settled
// ends uncharged by its owner (released at end of life), after the owner is
// gone (zero-reaped by the auditor), and after the lease closed (read from its
// durable record), never charging against the hold.
func TestNotStreamingHoldEndsUncharged(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("notstream"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	ps, log := fakePubSub(t)
	a, b := listen(t), listen(t)
	const far = time.Hour
	var ahead atomic.Int64
	bsClock := func() time.Time { return time.Now().Add(time.Duration(ahead.Load())) }
	configured := func(ln net.Listener) Config {
		cfg := config(ln)
		cfg.Owner.StreamReap = owner.StreamReap{}
		cfg.Store.LiveFor, cfg.Store.PublishDeadline, cfg.Store.Grace = far, far, 2*far
		cfg.HandOff = far
		cfg.Store.Window, cfg.Store.MaxLife = 24*far, far
		cfg.Owner.HeartbeatEvery, cfg.Owner.AnswerWait = far, far
		cfg.FrontDoor.OwnerWait, cfg.FrontDoor.PeerWait, cfg.FrontDoor.PublishWait, cfg.FrontDoor.PublishMax = far, far, far, far
		cfg.FrontDoor.AppendWithin, cfg.FrontDoor.AnswerWithin = far, 5*far
		cfg.Owner.TopUps.IdleAfter, cfg.Owner.TopUps.MaxLife = 24*far, 24*far
		cfg.Owner.RenewEvery, cfg.Runtime.CommitEvery, cfg.Ticker.Every, cfg.Pending.Every = 200*time.Millisecond,
			200*time.Millisecond, 200*time.Millisecond, 200*time.Millisecond
		return cfg
	}
	stops := map[net.Listener]func(){}
	for _, ln := range []net.Listener{a, b} {
		cfg := configured(ln)
		cfg.Auditor = false
		if ln == b {
			cfg.ownerClock = bsClock
		}
		stops[ln] = start(t, cfg, Clients{Spanner: db, PubSub: ps})
	}
	member := configured(a)
	member.Admission, member.Address, member.Listener = false, storetest.UniqueID("auditor"), nil
	member.auditorClock = func() time.Time { return bsClock().Add(72 * far) }
	s, err := store.New(db, member.Store)
	if err != nil {
		t.Fatal(err)
	}
	ws := ownedBy(t, db, b, a, b)
	gw := frontdoor.Gateway{Client: &http.Client{Timeout: far}, Base: "http://" + a.Addr().String()}

	type hold struct {
		name, sealed string
		at           frontdoor.Envelope
		outcome      string
		snapSeq      *int64
		digest       []byte
	}
	admitPlain := func(name string) *hold {
		t.Helper()
		x := &hold{name: name}
		eventually(t, 2*time.Minute, "non-streaming admission by b", func() (bool, error) {
			got, err := gw.Authorize(ctx, frontdoor.AuthorizeOf{
				Workspace: ws, Request: name, Estimate: 40, Stream: false, Boot: []byte("boot"),
			})
			if err != nil || got.Status != frontdoor.Admitted {
				return false, nil
			}
			x.sealed = got.Envelope
			x.at, err = frontdoor.Open(key, got.Envelope)
			return err == nil && x.at.Owner == b.Addr().String(), err
		})
		return x
	}
	settle := func(x *hold) frontdoor.TerminalAnswer {
		t.Helper()
		got, err := gw.Settle(ctx, frontdoor.SettleOf{
			Envelope: x.sealed, Charge: 35, Full: []byte(`{"charge":35}`), Money: []byte(`{"cost":35}`),
		})
		if err != nil {
			t.Fatalf("%s: late settle: %v", x.name, err)
		}
		return got
	}

	// 1. By its owner: released uncharged once end of life and grace elapse.
	byOwner := admitPlain("by_owner")
	byOwner.outcome = "released"
	ahead.Add(int64(4 * far))
	eventually(t, 2*time.Minute, "by_owner released by its owner", func() (bool, error) {
		for _, m := range log.Messages() {
			if r, err := record.Decode(m.Data); err == nil && r.Auth == byOwner.at.Auth && r.Kind == record.Release {
				return r.Charge == 0, nil
			}
		}
		return false, nil
	})
	if got := settle(byOwner); !reflect.DeepEqual(got, frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Release, Charge: 0}) {
		t.Fatalf("by_owner: late settle %+v, want release at 0", got)
	}

	// 2. After the owner is gone: handed off and zero-reaped by the auditor at 0.
	afterOwnerGone := admitPlain("after_owner_gone")
	zeroSeq := int64(0)
	afterOwnerGone.outcome = "reaped_snapshot"
	afterOwnerGone.snapSeq = &zeroSeq
	stops[b]()
	stopAuditor := start(t, member, Clients{Spanner: db, PubSub: ps})
	eventually(t, 2*time.Minute, "after_owner_gone zero-reaped", func() (bool, error) {
		d, err := s.Disposition(ctx, afterOwnerGone.at.Auth)
		return err == nil && d.Outcome == "reaped_snapshot" && d.Cost.Valid && d.Cost.Int64 == 0, err
	})

	holds := []*hold{byOwner, afterOwnerGone}
	leases := map[string]bool{}
	for _, x := range holds {
		leases[x.at.Lease] = true
	}
	for lease := range leases {
		eventually(t, 2*time.Minute, "lease closed and records written", func() (bool, error) {
			row, err := db.Single().ReadRow(ctx, "tr_lease", spanner.Key{ws, lease}, []string{"state", "retire_at"})
			if err != nil {
				return false, err
			}
			var state string
			var retire spanner.NullTime
			err = row.Columns(&state, &retire)
			return err == nil && state == "closed" && retire.Valid, err
		})
	}
	for _, x := range holds {
		if x.outcome == "reaped_snapshot" {
			row, err := db.Single().ReadRow(ctx, "tr_lease_record", spanner.Key{x.at.Auth, "generation"}, []string{"body"})
			if err != nil {
				t.Fatalf("%s: read full record: %v", x.name, err)
			}
			var body []byte
			if err := row.Columns(&body); err != nil {
				t.Fatal(err)
			}
			sum := sha256.Sum256(body)
			x.digest = sum[:]
		}
	}

	// 3. After the lease closed (both from winner and after lease row deletion from record).
	checkDispositions := func(from string) {
		t.Helper()
		for _, x := range holds {
			got, err := gw.Disposition(ctx, frontdoor.DispositionOf{Envelope: x.sealed})
			want := frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: x.outcome, Cost: 0, CostKnown: true,
				SnapshotSeq: x.snapSeq, Digest: x.digest,
			}
			if err != nil || !reflect.DeepEqual(got, want) {
				t.Errorf("%s (%s): disposition = %+v %v, want %+v", x.name, from, got, err, want)
			}
			if d, err := s.Disposition(ctx, x.at.Auth); err != nil || d.From != from {
				t.Errorf("%s (%s): store disposition from %q %v, want %q", x.name, from, d.From, err, from)
			}
		}
	}
	checkDispositions("winner")
	stopAuditor()
	for lease := range leases {
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.Delete("tr_lease", spanner.Key{ws, lease})}); err != nil {
			t.Fatal(err)
		}
	}
	checkDispositions("record")
	for _, x := range holds {
		want := frontdoor.TerminalAnswer{
			Status: frontdoor.Settled, Outcome: x.outcome, Cost: 0, CostKnown: true,
			SnapshotSeq: x.snapSeq, Digest: x.digest,
		}
		if got := settle(x); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: late settle after lease closed = %+v, want %+v", x.name, got, want)
		}
	}
}
