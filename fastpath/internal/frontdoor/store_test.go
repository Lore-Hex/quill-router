package frontdoor

import (
	"context"
	"fmt"
	"os"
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
	o, err := owner.New(ownerConfig(c, s), &fakeLog{records: map[string][][]byte{}})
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
			Key: key, Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second})
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	up, down := door(Direct{"node-a": local}), door(Direct{})

	var got Authorized
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if got = up.Authorize(ctx, AuthorizeOf{Workspace: ws, Request: "r1", Estimate: 40, Boot: []byte("boot")}); got.Status != Busy {
			break
		}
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
	dispCalls int
	failDisp  bool
}

func (c *countingStore) Disposition(ctx context.Context, authorization string) (store.Disposition, error) {
	c.dispCalls++
	if c.failDisp {
		return store.Disposition{}, errInjected
	}
	return c.Store.Disposition(ctx, authorization)
}

func TestFrontDoorAppendDispositionOnPriorRow(t *testing.T) {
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
		OwnerWait: time.Second, PublishWait: time.Second})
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
	if ans := door.Settle(ctx, s1); ans != (TerminalAnswer{Status: Recorded}) {
		t.Fatalf("first append: %+v", ans)
	}
	if cs.dispCalls != 0 {
		t.Fatalf("first append read disposition %d times, want 0", cs.dispCalls)
	}
	checkBooks(65, 15, 55, 10)

	// Same terminal while no winner is stored: reads disposition, still pending -> Recorded, one row.
	if ans := door.Settle(ctx, s1); ans != (TerminalAnswer{Status: Recorded}) {
		t.Fatalf("second append before winner: %+v", ans)
	}
	if cs.dispCalls != 1 {
		t.Fatalf("second append disposition reads %d, want 1", cs.dispCalls)
	}
	if rows, _, err := s.ReadHoldDrainRows(ctx, ref, auth1); err != nil || len(rows) != 1 || rows[0].DoorRaise != 15 {
		t.Fatalf("auth1 drain rows after retry: %+v %v", rows, err)
	}
	checkBooks(65, 15, 55, 10)

	// Different body while no winner is stored: writes second row with door_raise 0, still Recorded.
	s1b := SettleOf{Envelope: env1, Charge: 60, Full: []byte(`{"full":"a1-v2"}`), Money: []byte(`{"cost":60}`)}
	if ans := door.Settle(ctx, s1b); ans != (TerminalAnswer{Status: Recorded}) {
		t.Fatalf("other body before winner: %+v", ans)
	}
	if cs.dispCalls != 2 {
		t.Fatalf("other body disposition reads %d, want 2", cs.dispCalls)
	}
	rows, _, err := s.ReadHoldDrainRows(ctx, ref, auth1)
	if err != nil || len(rows) != 2 || rows[0].DoorRaise != 15 || rows[1].DoorRaise != 0 {
		t.Fatalf("auth1 drain rows: %+v %v", rows, err)
	}
	checkBooks(65, 15, 55, 10)

	// Drain the lease and commit auth1's winner without closing the lease.
	if ok, _, err := s.OwnerMarkDraining(ctx, store.Owner{Node: "node-a", Epoch: 1}, ref); err != nil || !ok {
		t.Fatalf("drain: %v %v", ok, err)
	}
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
		Winners:     []store.Winner{{AuthorizationID: auth1, Kind: "settle", Charge: 55, FromDrain: true, RecordID: rows[0].RecordID}},
	}})
	if err != nil || len(committed) != 1 || committed[0].Refused != "" {
		t.Fatalf("commit auth1 winner: %+v %v", committed, err)
	}
	version := committed[0].NewVersion

	wantWon := TerminalAnswer{Status: Settled, Outcome: "settled", Cost: 55, CostKnown: true}
	if ans := door.Settle(ctx, s1); ans != wantWon {
		t.Fatalf("repeat after winner: %+v, want %+v", ans, wantWon)
	}
	if cs.dispCalls != 3 {
		t.Fatalf("repeat after winner disposition reads %d, want 3", cs.dispCalls)
	}
	// A different terminal for auth1 also answers Settled once auth1 has a stored winner.
	if ans := door.Refund(ctx, RefundOf{Envelope: env1, Money: []byte(`{"cost":0}`)}); ans != wantWon {
		t.Fatalf("refund after winner: %+v, want %+v", ans, wantWon)
	}
	if cs.dispCalls != 4 {
		t.Fatalf("refund after winner disposition reads %d, want 4", cs.dispCalls)
	}
	checkBooks(65, 15, 55, 10)

	// Failed disposition read after an accepted append answers Recorded and is not tallied.
	door.TakeTally()
	cs.failDisp = true
	if ans := door.Settle(ctx, s1); ans != (TerminalAnswer{Status: Recorded}) {
		t.Fatalf("failed disposition: %+v", ans)
	}
	if cs.dispCalls != 5 {
		t.Fatalf("failed disposition read count %d, want 5", cs.dispCalls)
	}
	if got := door.TakeTally().Failed; got != (Failures{}) {
		t.Fatalf("failed disposition tally on accepted append: %+v, want zero", got)
	}
	cs.failDisp = false

	// First append for a second authorization still reads no disposition, even while draining.
	env2 := seal(auth2)
	s2 := SettleOf{Envelope: env2, Charge: 43, Full: []byte(`{"full":"a2-v1"}`), Money: []byte(`{"cost":43}`)}
	if ans := door.Settle(ctx, s2); ans != (TerminalAnswer{Status: Recorded}) {
		t.Fatalf("auth2 first append: %+v", ans)
	}
	if cs.dispCalls != 5 {
		t.Fatalf("auth2 first append read disposition, total %d, want 5", cs.dispCalls)
	}
	checkBooks(68, 18, 58, 10)

	// Close the lease and confirm a refused append's failed disposition answers Failed and is tallied.
	committed, _, err = s.Commit(ctx, []store.CommitRequest{{
		Ref: ref, ReadVersion: version,
		Money:   []store.MoneyOp{store.Book(0, 0)},
		Winners: []store.Winner{{AuthorizationID: auth2, Kind: "refund", Charge: 0, FromDrain: true, RecordID: "r-refund"}},
	}})
	if err != nil || len(committed) != 1 || committed[0].Refused != "" {
		t.Fatalf("commit auth2 winner: %+v %v", committed, err)
	}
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
	if ans := door.Settle(ctx, s2); ans != (TerminalAnswer{Status: Failed}) {
		t.Fatalf("closed failed disposition: %+v", ans)
	}
	if got := door.TakeTally().Failed; got != (Failures{Disposition: 1}) {
		t.Fatalf("closed failed disposition tally %+v, want Disposition=1", got)
	}
	cs.failDisp = false
	wantRefund := TerminalAnswer{Status: Settled, Outcome: "refunded", Cost: 0, CostKnown: true}
	if ans := door.Settle(ctx, s2); ans != wantRefund {
		t.Fatalf("closed auth2: %+v, want %+v", ans, wantRefund)
	}
	checkBooks(55, 18, 55, 0)
}
