package frontdoor

import (
	"context"
	"fmt"
	"os"
	"reflect"
	"runtime"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The front door's tests against the store run on the Spanner emulator, as
// the store's own do (fastpath/README.md); without it they skip, and the
// rest run on fakes.
var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "frontdoor tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "frontdoor tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "frontdoor tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

// TestAFrontDoorAgainstTheStore: an authorize is held under a lease the
// owner's top-up was granted; the request's settle, its owner not reached,
// is appended to the lease's drain log with its envelope's estimate, its
// charge above it raising the lease's allocation in the same write, and a
// retry of it finds its row; a refund the owner answers past its cutoff is
// appended too.
func TestAFrontDoorAgainstTheStore(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	s, err := store.New(shared, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member("node-a", 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	c := &clock{now: time.Now()}
	cfg := ownerConfig(c, s)
	cfg.AnswerWait = time.Hour // the emulator's time is real
	o, err := owner.New(cfg, &fakeLog{records: map[string][][]byte{}})
	if err != nil {
		t.Fatal(err)
	}
	defer o.Stop()
	local, err := NewLocal(o, "node-a", "us-central1", key)
	if err != nil {
		t.Fatal(err)
	}
	ev := &events{}
	records := &fakeRecords{ev: ev}
	door := func(to Owners) *FrontDoor {
		d, err := New(Config{Enabled: everyWorkspace, Owners: to, Store: s, Records: records, Members: fakeMembers{owners("node-a")},
			Key: key, Shards: func(string) int64 { return 1 }, OwnerWait: time.Minute, PublishWait: time.Minute})
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	up, down := door(Direct{"node-a": local}), door(Direct{})

	first := AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40, Boot: []byte("boot")}
	got := up.Authorize(ctx, first)
	for got.Status == Busy { // until the shard's lease is granted
		runtime.Gosched()
		got = up.Authorize(ctx, first)
	}
	if got.Status != Admitted {
		t.Fatalf("the authorize: %+v", got)
	}
	e, err := Open(key, got.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: e.Lease}
	before, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	full := []byte(`{"full":"record of r1"}`)
	settled := SettleOf{Envelope: got.Envelope, Charge: 55, Full: full, Money: []byte(`{"cost":55}`)}
	for i := 0; i < 2; i++ {
		if ans := down.Settle(ctx, settled); ans.Status != Recorded {
			t.Fatalf("settle %d with its owner not reached: %+v", i, ans)
		}
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, e.Auth)
	if err != nil {
		t.Fatal(err)
	}
	digest := digestOf(full)
	if len(rows) != 1 {
		t.Fatalf("the drain log's rows for the settle: %+v", rows)
	}
	r := rows[0]
	if r.RecordID != rowID(OwnerTerminal{Kind: "settle", Charge: 55, Digest: digest}, settled.Money) || r.Kind != "settle" ||
		r.Charge != 55 || r.Estimate != 40 ||
		r.DoorRaise != 15 || string(r.Digest) != string(digest) || string(r.Money) != `{"cost":55}` || r.Cause != "unreachable" {
		t.Fatalf("the settle's row: %+v", r)
	}
	after, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if after.Allocation != before.Allocation+15 || after.DoorRaised != before.DoorRaised+15 {
		t.Fatalf("the lease's allocation %d and raises %d, before %d and %d", after.Allocation, after.DoorRaised,
			before.Allocation, before.DoorRaised)
	}
	// Settles that state other money fields or another charge, with the
	// same full record, are other terminals: each has its row.
	for _, other := range []SettleOf{{Envelope: got.Envelope, Charge: 55, Full: full, Money: []byte(`{"cost":55,"x":1}`)},
		{Envelope: got.Envelope, Charge: 56, Full: full, Money: settled.Money}} {
		if ans := down.Settle(ctx, other); ans.Status != Recorded {
			t.Fatalf("another settle: %+v", ans)
		}
	}
	if rows, _, err = s.ReadHoldDrainRows(ctx, ref, e.Auth); err != nil || len(rows) != 3 {
		t.Fatalf("the hold's rows after two other settles: %d %v", len(rows), err)
	}

	got = up.Authorize(ctx, AuthorizeOf{Workspace: ws, Request: "r2", Estimate: 40, Boot: []byte("boot")})
	if got.Status != Admitted {
		t.Fatalf("the second authorize: %+v", got)
	}
	second, err := Open(key, got.Envelope)
	if err != nil {
		t.Fatal(err)
	}
	c.advance(time.Hour) // past every lease's cutoff
	if ans := up.Refund(ctx, RefundOf{Envelope: got.Envelope, Money: []byte(`{"cost":0}`)}); ans.Status != Recorded {
		t.Fatalf("a refund its owner answers past its cutoff: %+v", ans)
	}
	rows, _, err = s.ReadHoldDrainRows(ctx, store.LeaseRef{Workspace: ws, LeaseID: second.Lease}, second.Auth)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 || rows[0].RecordID != rowID(OwnerTerminal{Kind: "refund"}, []byte(`{"cost":0}`)) ||
		rows[0].Kind != "refund" || rows[0].Charge != 0 ||
		rows[0].Estimate != 40 || rows[0].Cause != "past_cutoff" {
		t.Fatalf("the refund's rows: %+v", rows)
	}
}

type countingStore struct {
	*store.Store
	dispCalls, writtenCalls int
	failDisp, failWritten   bool
}

func (c *countingStore) Disposition(ctx context.Context, authorization string) (store.Disposition, error) {
	c.dispCalls++
	if c.failDisp {
		return store.Disposition{}, errInjected
	}
	return c.Store.Disposition(ctx, authorization)
}

func (c *countingStore) WrittenDisposition(ctx context.Context, authorization string) (store.Disposition, error) {
	c.writtenCalls++
	if c.failWritten {
		return store.Disposition{}, errInjected
	}
	return c.Store.WrittenDisposition(ctx, authorization)
}

func TestAnAppendWithAnEarlierRowAnswersOnceDecided(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	s, err := store.New(shared, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member("node-a", 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(40), "trust_tier": int64(3)}),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(1), "total_credits": int64(100), "trust_tier": int64(3)}),
	}); err != nil {
		t.Fatal(err)
	}
	leaseID := store.NewLeaseID()
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	granted, err := s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: leaseID, Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 50})
	if err != nil || granted.Refused != "" {
		t.Fatalf("grant: %+v %v", granted, err)
	}
	auth1, err := store.NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}
	auth2, err := store.NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}
	seal := func(auth string) string {
		t.Helper()
		sealed, err := Seal(key, Envelope{Auth: auth, Workspace: ws, Lease: leaseID, Owner: "node-a",
			Estimate: 40, EndOfLife: start.Add(time.Hour)})
		if err != nil {
			t.Fatal(err)
		}
		return sealed
	}
	cs := &countingStore{Store: s}
	door, err := New(Config{Enabled: everyWorkspace, Owners: Direct{}, Store: cs, Records: &fakeRecords{ev: &events{}},
		Members: fakeMembers{owners("node-a")}, Key: key, Shards: func(string) int64 { return 1 },
		OwnerWait: time.Minute, PublishWait: time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	checkBooks := func(wantAlloc, wantRaised, wantDonor0, wantDonor1 int64) {
		t.Helper()
		l, _, err := s.ReadLease(ctx, ref)
		if err != nil {
			t.Fatal(err)
		}
		if l.Allocation != wantAlloc || l.DoorRaised != wantRaised {
			t.Fatalf("lease: allocation %d, door_raised %d; want %d, %d", l.Allocation, l.DoorRaised, wantAlloc, wantRaised)
		}
		var donors []store.Donor
		err = shared.Single().Query(ctx, spanner.Statement{
			SQL:    `SELECT credit_shard, allocation FROM tr_lease_donor WHERE workspace_id = @w AND lease_id = @l ORDER BY credit_shard`,
			Params: map[string]any{"w": ws, "l": leaseID},
		}).Do(func(row *spanner.Row) error {
			var d store.Donor
			if err := row.Columns(&d.Shard, &d.Allocation); err != nil {
				return err
			}
			donors = append(donors, d)
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
		if len(donors) != 2 || donors[0] != (store.Donor{Shard: 0, Allocation: wantDonor0}) ||
			donors[1] != (store.Donor{Shard: 1, Allocation: wantDonor1}) {
			t.Fatalf("donors: %+v; want shard 0=%d, shard 1=%d", donors, wantDonor0, wantDonor1)
		}
		if problems, err := s.CheckIdentity(ctx, ws); err != nil || len(problems) > 0 {
			t.Fatalf("identity: %v %v", problems, err)
		}
	}

	env1 := seal(auth1)
	s1 := SettleOf{Envelope: env1, Charge: 55, Full: []byte(`{"full":"a1-v1"}`), Money: []byte(`{"cost":55}`)}
	if ans := door.Settle(ctx, s1); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("first append: %+v", ans)
	}
	reads := func(what string, lease, record int) {
		t.Helper()
		if cs.dispCalls != lease || cs.writtenCalls != record {
			t.Fatalf("%s: %d reads of the lease and %d of the record, want %d and %d", what, cs.dispCalls, cs.writtenCalls, lease, record)
		}
	}
	reads("first append", 0, 0)
	checkBooks(65, 15, 55, 10)

	// The same terminal with no winner stored: still Recorded, one row.
	if ans := door.Settle(ctx, s1); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("repeat before the winner: %+v", ans)
	}
	reads("repeat before the winner", 0, 1)
	if rows, _, err := s.ReadHoldDrainRows(ctx, ref, auth1); err != nil || len(rows) != 1 || rows[0].DoorRaise != 15 {
		t.Fatalf("auth1 drain rows after the repeat: %+v %v", rows, err)
	}
	checkBooks(65, 15, 55, 10)

	// Another body: a second row, which raises nothing.
	s1b := SettleOf{Envelope: env1, Charge: 60, Full: []byte(`{"full":"a1-v2"}`), Money: []byte(`{"cost":60}`)}
	if ans := door.Settle(ctx, s1b); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("other body before the winner: %+v", ans)
	}
	reads("other body before the winner", 0, 2)
	rows1, _, err := s.ReadHoldDrainRows(ctx, ref, auth1)
	if err != nil || len(rows1) != 2 || rows1[0].DoorRaise != 15 || rows1[1].DoorRaise != 0 {
		t.Fatalf("auth1 drain rows: %+v %v", rows1, err)
	}
	checkBooks(65, 15, 55, 10)

	if ok, _, err := s.OwnerMarkDraining(ctx, store.Owner{Node: "node-a", Epoch: 1}, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}

	// Another authorization's refund, then its settle: the settle's row is not
	// its first, so it raises nothing though it is past the estimate.
	env2 := seal(auth2)
	s2 := SettleOf{Envelope: env2, Charge: 43, Full: []byte(`{"full":"a2"}`), Money: []byte(`{"cost":43}`)}
	if ans := door.Refund(ctx, RefundOf{Envelope: env2, Money: []byte(`{"cost":0}`)}); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("auth2 refund: %+v", ans)
	}
	reads("auth2 refund", 0, 2)
	if ans := door.Settle(ctx, s2); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("auth2 settle after its refund: %+v", ans)
	}
	reads("auth2 settle after its refund", 0, 3)
	rows2, _, err := s.ReadHoldDrainRows(ctx, ref, auth2)
	if err != nil || len(rows2) != 2 || rows2[0].Kind != "refund" || rows2[1].Kind != "settle" || rows2[1].DoorRaise != 0 {
		t.Fatalf("auth2 drain rows: %+v %v", rows2, err)
	}
	checkBooks(65, 15, 55, 10)

	// The auditor stores both winners, each the first in the log's order.
	listed := int64(0)
	bound, _, err := s.Commit(ctx, []store.CommitRequest{{
		Ref:            ref,
		Boundary:       &store.Boundary{S: 0, T: time.Now().UTC()},
		HoldsListedSeq: &listed,
	}})
	if err != nil || len(bound) != 1 || bound[0].Refused != "" {
		t.Fatalf("commit boundary: %+v %v", bound, err)
	}
	committed, _, err := s.Commit(ctx, []store.CommitRequest{{
		Ref:         ref,
		ReadVersion: bound[0].NewVersion,
		Money:       []store.MoneyOp{store.Book(55, 0)},
		Winners: []store.Winner{
			{AuthorizationID: auth1, Kind: "settle", Charge: 55, FromDrain: true, RecordID: rows1[0].RecordID},
			{AuthorizationID: auth2, Kind: "refund", Charge: 0, FromDrain: true, RecordID: rows2[0].RecordID},
		},
	}})
	if err != nil || len(committed) != 1 || committed[0].Refused != "" {
		t.Fatalf("commit the winners: %+v %v", committed, err)
	}

	// A winner with no written record yet: still Recorded, so the gateway asks again.
	if ans := door.Settle(ctx, s1); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("repeat before the record: %+v", ans)
	}
	reads("repeat before the record", 0, 4)
	if err := s.WriteRecords(ctx, []store.LeaseRecord{
		{AuthorizationID: auth1, Kind: "generation", Ref: ref, Outcome: "settled",
			Cost: spanner.NullInt64{Int64: 55, Valid: true}, Body: []byte(`{}`)},
		{AuthorizationID: auth2, Kind: "disposition", Ref: ref, Outcome: "refunded",
			Cost: spanner.NullInt64{Int64: 0, Valid: true}, Body: []byte(`{}`)},
	}); err != nil {
		t.Fatal(err)
	}

	// Every later terminal of either gets its winner, with the lease still open.
	wantWon := TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}
	if ans := door.Settle(ctx, s1); !reflect.DeepEqual(ans, wantWon) {
		t.Fatalf("repeat after the record: %+v, want %+v", ans, wantWon)
	}
	if ans := door.Refund(ctx, RefundOf{Envelope: env1, Money: []byte(`{"cost":0}`)}); !reflect.DeepEqual(ans, wantWon) {
		t.Fatalf("refund after the record: %+v, want %+v", ans, wantWon)
	}
	wantRefund := TerminalAnswer{Status: Settled, Outcome: "refunded", Cost: 0, CostKnown: true}
	if ans := door.Settle(ctx, s2); !reflect.DeepEqual(ans, wantRefund) {
		t.Fatalf("auth2 after its record: %+v, want %+v", ans, wantRefund)
	}
	reads("after the records", 0, 7)
	checkBooks(65, 15, 55, 10)

	// A read that fails leaves an accepted append Recorded, and out of the tally.
	door.TakeTally()
	cs.failWritten = true
	if ans := door.Settle(ctx, s1); !reflect.DeepEqual(ans, TerminalAnswer{Status: Recorded}) {
		t.Fatalf("failed read of the record: %+v", ans)
	}
	if got := door.TakeTally().Failed; got != (Failures{}) {
		t.Fatalf("failed read of the record: tally %+v, want none", got)
	}

	// Closed, the lease refuses the append, and the whole disposition answers.
	_, readAt, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	leaseRow, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	closed, err := s.CloseLease(ctx, ref, committed[0].NewVersion, readAt, leaseRow.Expiry)
	if err != nil || closed.Refused != "" {
		t.Fatalf("close: %+v %v", closed, err)
	}
	cs.failDisp = true
	if ans := door.Settle(ctx, s2); !reflect.DeepEqual(ans, TerminalAnswer{Status: Failed}) {
		t.Fatalf("closed with a failed read: %+v", ans)
	}
	if got := door.TakeTally().Failed; got != (Failures{Disposition: 1}) {
		t.Fatalf("closed with a failed read: tally %+v, want Disposition=1", got)
	}
	cs.failDisp = false
	if ans := door.Settle(ctx, s2); !reflect.DeepEqual(ans, wantRefund) {
		t.Fatalf("auth2 once closed: %+v, want %+v", ans, wantRefund)
	}
	reads("once closed", 2, 8)
	checkBooks(55, 15, 55, 0)
}
