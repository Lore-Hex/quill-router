package auditor

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

var (
	ref      = store.LeaseRef{Workspace: "ws-1", LeaseID: "lease-1"}
	start    = time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)
	deadline = start.Add(time.Minute)
	fence    = start.Add(10 * time.Minute)
	boot     = []byte("boot-1")
)

func sum(s string) []byte {
	h := sha256.Sum256([]byte(s))
	return h[:]
}

// loaded is a lease as store.Load reads it: open, or draining with its fence.
func loaded(state string) store.Loaded {
	l := store.Lease{Ref: ref, State: state, Granted: 1000, Allocation: 1000, CommitVersion: 3}
	if state == "draining" {
		l.FenceTime = spanner.NullTime{Time: fence, Valid: true}
	}
	return store.Loaded{Lease: l}
}

func load(t *testing.T, state string) *Lease {
	t.Helper()
	l, err := Load(ref, loaded(state), 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func owner(seq int64, kind record.Kind) record.Record {
	return record.Record{Version: record.Version, Lease: "lease-1", Epoch: 1, Seq: seq, Kind: kind}
}

func hb(seq int64, auth string, gseq, running int64) record.Record {
	r := owner(seq, record.Heartbeat)
	r.Auth, r.Estimate = auth, 100
	r.Snapshot = &record.Snapshot{GatewaySeq: gseq, Hash: sum(fmt.Sprintf("%s@%d", auth, gseq)),
		Usage: fmt.Appendf(nil, `{"tokens":%d}`, gseq), Running: running, Deadline: deadline}
	if gseq == 1 {
		r.First, r.Basis = true, []byte("terms")
	}
	return r
}

func settle(seq int64, auth string, charge, shortfall int64) record.Record {
	r := owner(seq, record.Settle)
	r.Auth, r.Estimate, r.Charge, r.Shortfall, r.Digest = auth, 100, charge, shortfall, sum("full "+auth)
	return r
}

func refund(seq int64, auth string) record.Record {
	r := owner(seq, record.Refund)
	r.Auth, r.Estimate, r.Boot = auth, 100, boot
	return r
}

func ckpt(seq int64, c record.CheckpointOf) record.Record {
	r := owner(seq, record.Checkpoint)
	r.Checkpoint = &c
	return r
}

func tick(n int64, at time.Time) record.Record {
	return record.Record{Version: record.Version, Lease: "lease-1", Kind: record.Tick, TickNumber: n, TickAt: at}
}

func chunkRec(seq int64, holds ...record.HeldHold) record.Record {
	r := owner(seq, record.Handoff)
	r.Holds = holds
	return r
}

func manifestRec(seq int64, d []byte, seqs ...int64) record.Record {
	r := owner(seq, record.Manifest)
	r.Manifest = &record.ManifestOf{Chunks: len(seqs), HoldsDigest: d, Seqs: seqs}
	return r
}

func digestOf(t *testing.T, holds ...record.HeldHold) []byte {
	t.Helper()
	d, err := record.HoldsDigest(holds)
	if err != nil {
		t.Fatal(err)
	}
	return d
}

// workOf is an owner terminal's pending work as its winner stores it.
func workOf(r record.Record) []byte {
	return encoded(Work{V: 1, Estimate: r.Estimate, Digest: r.Digest, Boot: r.Boot, SnapshotSeq: r.SnapshotSeq})
}

func apply(t *testing.T, l *Lease, want Outcome, rs ...record.Record) {
	t.Helper()
	for _, r := range rs {
		if err := r.Validate(); err != nil {
			t.Fatalf("the test's record %+v: %v", r, err)
		}
		got, err := l.Apply(r, start)
		if err != nil || got != want {
			t.Fatalf("applying %s %d: %v %v, want %v", r.Kind, r.Seq, got, err, want)
		}
	}
}

// TestTheMemberAppliesALeasesRecords: heartbeats keep the open holds'
// latest snapshots, the first terminal for each authorization wins and is
// booked with its record's shortfall total, and the commit carries it all
// with the progress and the audit's sum.
func TestTheMemberAppliesALeasesRecords(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, hb(1, "a", 1, 10), hb(2, "b", 1, 5), hb(3, "a", 2, 30), settle(4, "a", 150, 50),
		ckpt(5, record.CheckpointOf{Consumed: 150, Open: 1, OpenSum: 100, LatestEnd: deadline, KeyStatus: 7}))
	req := l.Request()
	b := hb(2, "b", 1, 5)
	wantHold := store.HoldRow{AuthorizationID: "b", Estimate: 100, Deadline: deadline,
		SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: b.Snapshot.Hash,
		SnapshotUsage: b.Snapshot.Usage, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
		SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}, ReapBasis: []byte("terms")}
	switch {
	case req.Ref != ref || req.ReadVersion != 3 || req.AppliedSeq != 5 || req.AuditOsum != 150 || req.AuditFault != nil:
		t.Fatalf("the commit: %+v", req)
	case !reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(150, 50), store.Checkpoint(5, 0, 100)}):
		t.Fatalf("the money: %+v", req.Money)
	case !reflect.DeepEqual(req.Winners, []store.Winner{{AuthorizationID: "a", Kind: "settle", Charge: 150, RecordID: "o4",
		Work: workOf(settle(4, "a", 150, 50))}}):
		t.Fatalf("the winners: %+v", req.Winners)
	case len(req.PutHolds) != 1 || !reflect.DeepEqual(req.PutHolds[0], wantHold):
		t.Fatalf("the holds: %+v, want %+v", req.PutHolds, wantHold)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open"}); err != nil {
		t.Fatal(err)
	}
	if l.Dirty() {
		t.Fatal("dirty after its commit")
	}
	apply(t, l, Applied, refund(6, "b"))
	req = l.Request()
	if req.ReadVersion != 4 || req.AppliedSeq != 6 || len(req.PutHolds) != 0 ||
		!reflect.DeepEqual(req.Winners, []store.Winner{{AuthorizationID: "b", Kind: "refund", RecordID: "o6",
			Work: workOf(refund(6, "b"))}}) ||
		!reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(0, 0)}) {
		t.Fatalf("the next commit: %+v", req)
	}
}

// TestALaterTerminalChargesNothing, though the audit's sum counts it, and
// its shortfall total, if higher, still raises the stored one.
func TestALaterTerminalChargesNothing(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 80, 0), settle(2, "a", 300, 40))
	req := l.Request()
	if req.AuditOsum != 380 || len(req.Winners) != 1 ||
		!reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(80, 0), store.Book(0, 40)}) {
		t.Fatalf("the commit: %+v", req)
	}
}

// TestRedeliveriesAndGaps: an owner record at or below the progress is a
// redelivery; one past the next is a gap, applied not at all.
func TestRedeliveriesAndGaps(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, hb(1, "a", 1, 10), hb(2, "a", 2, 20))
	apply(t, l, Skipped, hb(1, "a", 1, 10), hb(2, "a", 2, 20))
	before := l.Request()
	apply(t, l, Gap, settle(4, "a", 30, 0))
	if after := l.Request(); !reflect.DeepEqual(after, before) {
		t.Fatalf("a gap changed what the member applied: %+v, then %+v", before, after)
	}
}

// TestTheCheckpointAudit: a checkpoint's consumed must be what the owner's
// terminals with lower numbers charged; the first difference is the fault
// the commit stores. A return leaves the allocation; a final checkpoint
// lists the open holds.
func TestTheCheckpointAudit(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 80, 0), ckpt(2, record.CheckpointOf{Consumed: 70, KeyStatus: 7}),
		ckpt(3, record.CheckpointOf{Consumed: 60, KeyStatus: 7, Return: 25}),
		ckpt(4, record.CheckpointOf{Consumed: 80, KeyStatus: 7, Final: true}))
	req := l.Request()
	if req.AuditFault == nil || *req.AuditFault != 2 || req.HoldsListedSeq == nil || *req.HoldsListedSeq != 4 ||
		!reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(80, 0), store.Checkpoint(3, 25, 0)}) {
		t.Fatalf("the commit: %+v", req)
	}
}

// TestTheFenceTickStoresS: on a draining lease, a tick before the fence F
// plus the skew is only a tick; the first at or after it makes S the
// highest owner sequence number applied, with T its publish time. Owner
// records after it are ignored, and a redelivered tick skipped.
func TestTheFenceTickStoresS(t *testing.T) {
	quiet := load(t, "draining")
	if got, _ := quiet.Apply(tick(1, fence.Add(time.Second)), start); got != Applied || quiet.Dirty() {
		t.Fatalf("an early tick on a lease with nothing applied: %v, dirty %v", got, quiet.Dirty())
	}
	l := load(t, "draining")
	apply(t, l, Applied, hb(1, "a", 1, 10), settle(2, "b", 40, 0))
	if got, err := l.Apply(tick(1, fence.Add(time.Second)), start); err != nil || got != Applied {
		t.Fatalf("an early tick: %v %v", got, err)
	}
	if req := l.Request(); req.Boundary != nil || req.LastTick != 1 {
		t.Fatalf("an early tick stored S: %+v", req)
	}
	published := fence.Add(3 * time.Second)
	if got, err := l.Apply(tick(2, fence.Add(2*time.Second)), published); err != nil || got != Applied {
		t.Fatalf("the fence tick: %v %v", got, err)
	}
	if got, _ := l.Apply(tick(2, fence.Add(2*time.Second)), published); got != Skipped {
		t.Fatalf("a redelivered tick: %v", got)
	}
	apply(t, l, Skipped, settle(3, "a", 50, 0))
	req := l.Request()
	if req.Boundary == nil || *req.Boundary != (store.Boundary{S: 2, T: published}) || req.AppliedSeq != 2 ||
		req.LastTick != 2 {
		t.Fatalf("the commit with S: %+v", req)
	}
}

// TestAMemberBehindReadsTheLease: a tick for a lease the member loaded open
// waits for its fence; an owner record of a lease it knows has drained, for
// its winners. Then each applies.
func TestAMemberBehindReadsTheLease(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 40, 0))
	if got, _ := l.Apply(tick(1, fence.Add(time.Hour)), start); got != Behind {
		t.Fatalf("a tick for a lease loaded open: %v", got)
	}
	lease := loaded("draining").Lease
	if err := l.Drained(lease); err != nil {
		t.Fatal(err)
	}
	if got, _ := l.Apply(settle(2, "b", 7, 0), start); got != Behind {
		t.Fatalf("an owner record of a lease known drained, its winners not loaded: %v", got)
	}
	packs := []store.Pack{{CommitVersion: 2, Winners: []store.Winner{{AuthorizationID: "c", Kind: "refund", RecordID: "o9"}}}}
	if err := l.LoadWinners(lease, packs); err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, settle(2, "b", 7, 0))
	if got, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil || got != Applied {
		t.Fatalf("the tick after: %v %v", got, err)
	}
	if req := l.Request(); len(req.Winners) != 2 || req.Winners[0].AuthorizationID != "a" ||
		req.Winners[1].AuthorizationID != "b" || req.Boundary == nil {
		t.Fatalf("the commit with S: %+v", req)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	if err := l.ApplyRow(store.DrainRow{AuthorizationID: "c", RecordID: "d1", Kind: "settle", Charge: 9}); err != nil {
		t.Fatal(err)
	}
	if req := l.Request(); len(req.Winners) != 0 {
		t.Fatalf("a row for a stored winner was decided: %+v", req.Winners)
	}
}

// TestDrainRowsAfterS: once S is stored the drain log's rows are booked in
// order after the owner's records, the first for an authorization winning,
// each with its pending work; before S is stored, by a commit before the
// rows' (AuditorCommit's StoredSFirst), none is.
func TestDrainRowsAfterS(t *testing.T) {
	l := load(t, "draining")
	apply(t, l, Applied, settle(1, "a", 40, 0))
	row := func(auth, id string, charge int64) store.DrainRow {
		return store.DrainRow{AuthorizationID: auth, RecordID: id, Kind: "settle", Charge: charge, Estimate: 10,
			Digest: sum("full " + id), Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}}
	}
	if err := l.ApplyRow(row("b", "d1", 5)); err == nil {
		t.Fatal("a drain-log row before S")
	}
	if _, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil {
		t.Fatal(err)
	}
	if err := l.ApplyRow(row("b", "d1", 5)); err == nil {
		t.Fatal("a drain-log row before S is stored")
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	for _, r := range []store.DrainRow{row("a", "d0", 99), row("b", "d1", 5), row("b", "d2", 7)} {
		if err := l.ApplyRow(r); err != nil {
			t.Fatal(err)
		}
	}
	req := l.Request()
	want := []store.Winner{{AuthorizationID: "b", Kind: "settle", Charge: 5, FromDrain: true, RecordID: "d1",
		Work: encoded(Work{V: 1, Estimate: 10, Digest: sum("full d1"), Money: []byte(`{"m":1}`), Cause: "past_cutoff",
			SnapshotSeq: 3})}}
	if !reflect.DeepEqual(req.Winners, want) || !reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(5, 0)}) {
		t.Fatalf("the commit: %+v", req)
	}
}

// TestADrainLogRefundsWorkCarriesItsHoldsBootBinding: a refund row's
// pending work states the boot binding its hold's row keeps, the owner's
// statement on the first heartbeat record, since a refund has no full
// record to read one from; a settle row's does not, its staged full record
// stating it; and a refund row for a hold the member never saw carries the
// one its money fields state, or none.
func TestADrainLogRefundsWorkCarriesItsHoldsBootBinding(t *testing.T) {
	l := load(t, "draining")
	first := hb(1, "a", 1, 10)
	first.Boot = boot
	second := hb(2, "b", 1, 10)
	second.Boot = boot
	third := hb(3, "e", 1, 10)
	third.Boot = boot
	apply(t, l, Applied, first, second, third)
	if _, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil {
		t.Fatal(err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	// As the control plane and the edge write it.
	money, stated := []byte(`{}`), []byte(`{"boot":"Ym9vdC1k","charge":0,"estimate":100}`)
	for _, r := range []store.DrainRow{
		{AuthorizationID: "a", RecordID: "ra", Kind: "refund", Estimate: 100, Money: money, Cause: "unreachable"},
		{AuthorizationID: "b", RecordID: "sb", Kind: "settle", Charge: 5, Estimate: 100, Digest: sum("full sb"),
			Money: money, Cause: "past_cutoff"},
		{AuthorizationID: "c", RecordID: "rc", Kind: "refund", Estimate: 100, Money: money, Cause: "unreachable"},
		{AuthorizationID: "d", RecordID: "rd", Kind: "refund", Estimate: 100, Money: stated, Cause: "unreachable"},
		{AuthorizationID: "e", RecordID: "re", Kind: "refund", Estimate: 100, Money: stated, Cause: "unreachable"},
		{AuthorizationID: "f", RecordID: "sf", Kind: "settle", Charge: 5, Estimate: 100, Digest: sum("full sf"),
			Money: stated, Cause: "unreachable"},
	} {
		if err := l.ApplyRow(r); err != nil {
			t.Fatal(err)
		}
	}
	req := l.Request()
	want := []store.Winner{
		{AuthorizationID: "a", Kind: "refund", FromDrain: true, RecordID: "ra",
			Work: encoded(Work{V: 1, Estimate: 100, Boot: boot, Money: money, Cause: "unreachable"})},
		{AuthorizationID: "b", Kind: "settle", Charge: 5, FromDrain: true, RecordID: "sb",
			Work: encoded(Work{V: 1, Estimate: 100, Digest: sum("full sb"), Money: money, Cause: "past_cutoff"})},
		{AuthorizationID: "c", Kind: "refund", FromDrain: true, RecordID: "rc",
			Work: encoded(Work{V: 1, Estimate: 100, Money: money, Cause: "unreachable"})},
		{AuthorizationID: "d", Kind: "refund", FromDrain: true, RecordID: "rd",
			Work: encoded(Work{V: 1, Estimate: 100, Boot: []byte("boot-d"), Money: stated, Cause: "unreachable"})},
		{AuthorizationID: "e", Kind: "refund", FromDrain: true, RecordID: "re",
			Work: encoded(Work{V: 1, Estimate: 100, Boot: boot, Money: stated, Cause: "unreachable"})},
		{AuthorizationID: "f", Kind: "settle", Charge: 5, FromDrain: true, RecordID: "sf",
			Work: encoded(Work{V: 1, Estimate: 100, Digest: sum("full sf"), Money: stated, Cause: "unreachable"})},
	}
	if !reflect.DeepEqual(req.Winners, want) {
		t.Fatalf("the winners %+v, want %+v", req.Winners, want)
	}
}

// TestAHandOffListsTheHoldsWhole: a manifest lists the open holds only with
// every chunk it names applied and their holds' digest its own; a hold
// decided already is not put again.
func TestAHandOffListsTheHoldsWhole(t *testing.T) {
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	digest, err := record.HoldsDigest(held)
	if err != nil {
		t.Fatal(err)
	}
	first, err := record.HoldsDigest(held[:1])
	if err != nil {
		t.Fatal(err)
	}
	chunk, manifest := chunkRec, manifestRec
	for name, c := range map[string]struct {
		rs     []record.Record
		listed int64
		put    []string
	}{
		"whole":          {[]record.Record{chunk(1, held[0]), chunk(2, held[1]), manifest(3, digest, 1, 2)}, 3, []string{"a", "b"}},
		"a chunk short":  {[]record.Record{chunk(1, held[0]), manifest(2, digest, 1, 3)}, 0, nil},
		"another digest": {[]record.Record{chunk(1, held[0]), chunk(2, held[1]), manifest(3, sum("x"), 1, 2)}, 0, nil},
		// A record it names that is no chunk counts as one missing, though
		// the digest is the chunks' found.
		"a heartbeat named": {[]record.Record{chunk(1, held[0]), hb(2, "c", 1, 1), manifest(3, first, 1, 2)}, 0, []string{"c"}},
		"a hold decided":    {[]record.Record{settle(1, "a", 9, 0), chunk(2, held...), manifest(3, digest, 2)}, 3, []string{"b"}},
	} {
		l := load(t, "open")
		if err := l.LoadWinners(loaded("open").Lease, nil); err != nil {
			t.Fatal(err)
		}
		for _, r := range c.rs {
			if _, err := l.Apply(r, start); err != nil {
				t.Fatalf("%s: %v", name, err)
			}
		}
		req := l.Request()
		var put []string
		for _, h := range req.PutHolds {
			put = append(put, h.AuthorizationID)
			if h.Listed != (c.listed != 0) {
				t.Fatalf("%s: hold %+v", name, h)
			}
		}
		if (req.HoldsListedSeq != nil) != (c.listed != 0) || (c.listed != 0 && *req.HoldsListedSeq != c.listed) ||
			!slices.Equal(put, c.put) {
			t.Fatalf("%s: listed at %v, holds %+v", name, req.HoldsListedSeq, req.PutHolds)
		}
	}
}

// TestAListingIsStoredOnce: a lease whose holds are listed already lists
// them at no later record.
func TestAListingIsStoredOnce(t *testing.T) {
	loaded := loaded("open")
	loaded.Lease.HoldsListedSeq = spanner.NullInt64{Int64: 2, Valid: true}
	loaded.Lease.AppliedSeq = 2
	l, err := Load(ref, loaded, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, ckpt(3, record.CheckpointOf{Final: true}))
	if req := l.Request(); req.HoldsListedSeq != nil {
		t.Fatalf("listed again at %d", *req.HoldsListedSeq)
	}
	l = load(t, "open")
	apply(t, l, Applied, ckpt(1, record.CheckpointOf{Final: true}), ckpt(2, record.CheckpointOf{Final: true}))
	if req := l.Request(); req.HoldsListedSeq == nil || *req.HoldsListedSeq != 1 {
		t.Fatalf("listed at %v, and the first listing was at 1", req.HoldsListedSeq)
	}
}

// TestAHoldsRowKeepsItsFirstHeartbeatsBasis, and a commit puts the holds
// in order of their authorizations; a heartbeat after its hold's terminal
// keeps no hold.
func TestAHoldsRowKeepsItsFirstHeartbeatsBasis(t *testing.T) {
	l := load(t, "open")
	auths := []string{"e", "c", "a", "d", "b"}
	for i, auth := range auths {
		apply(t, l, Applied, hb(int64(i+1), auth, 1, 1))
	}
	apply(t, l, Applied, hb(6, "c", 2, 3), settle(7, "f", 1, 0), hb(8, "f", 1, 1))
	req := l.Request()
	var put []string
	for _, h := range req.PutHolds {
		put = append(put, h.AuthorizationID)
		if !bytes.Equal(h.ReapBasis, []byte("terms")) {
			t.Fatalf("hold %s's basis %q", h.AuthorizationID, h.ReapBasis)
		}
	}
	if !slices.Equal(put, []string{"a", "b", "c", "d", "e"}) || req.PutHolds[2].RunningCharge.Int64 != 3 {
		t.Fatalf("the holds put: %+v", req.PutHolds)
	}
}

// TestAnAdoptedTerminalWinsByItsRow: a terminal that adopts a drain-log
// row is stored under the row's record ID, which is how its copy in the
// drain log is known.
func TestAnAdoptedTerminalWinsByItsRow(t *testing.T) {
	l := load(t, "open")
	r := settle(1, "a", 40, 0)
	r.Drain = "d-7"
	apply(t, l, Applied, r)
	if req := l.Request(); len(req.Winners) != 1 || req.Winners[0].RecordID != "d-7" {
		t.Fatalf("the adopted winner: %+v", req.Winners)
	}
}

// TestAClosedLeaseIsNotLoaded, and a lease with no fence has not drained.
func TestAClosedLeaseIsNotLoaded(t *testing.T) {
	if _, err := Load(ref, loaded("closed"), 2*time.Second); err == nil {
		t.Fatal("a closed lease loaded")
	}
	l := load(t, "open")
	if err := l.Drained(loaded("open").Lease); err == nil {
		t.Fatal("an open lease drained")
	}
}

// TestARefusedCommitRereads: the member re-reads after its commit is
// refused, and keeps what it applied after one taken.
func TestARefusedCommitRereads(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 40, 0))
	if err := l.Committed(store.CommitResult{Ref: ref, Refused: store.RefusedVersion}); !errors.Is(err, ErrReread) {
		t.Fatalf("a refused commit: %v", err)
	}
	if !l.Dirty() {
		t.Fatal("a refused commit dropped what the member applied")
	}
}

// TestACommitTellsTheMemberTheLeaseDrained: a commit that finds the lease
// draining leaves the member needing its winners for owner records, and its
// fence for ticks.
func TestACommitTellsTheMemberTheLeaseDrained(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 40, 0))
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	if got, _ := l.Apply(settle(2, "b", 7, 0), start); got != Behind {
		t.Fatalf("an owner record after a commit found the lease draining: %v", got)
	}
	if got, _ := l.Apply(tick(1, fence.Add(time.Hour)), start); got != Behind {
		t.Fatalf("a tick before the fence is read: %v", got)
	}
	if err := l.LoadWinners(loaded("draining").Lease, nil); err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, settle(2, "b", 7, 0))
}

// TestAManifestKeepsTheNewerSnapshot: a hold whose heartbeat the member
// applied after its chunk was cut keeps that snapshot, and its basis, when
// the manifest lists it; one whose chunk has an older snapshot than its row
// keeps the row's.
func TestAManifestKeepsTheNewerSnapshot(t *testing.T) {
	l := load(t, "open")
	if err := l.LoadWinners(loaded("open").Lease, nil); err != nil {
		t.Fatal(err)
	}
	b1 := hb(1, "b", 1, 10)
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 100, Deadline: deadline, Boot: boot, Snapshot: b1.Snapshot, SnapshotSeq: 1, Basis: b1.Basis}}
	apply(t, l, Applied, b1, hb(2, "b", 2, 20), chunkRec(3, held...), hb(4, "a", 1, 5),
		manifestRec(5, digestOf(t, held...), 3))
	a4, b2 := hb(4, "a", 1, 5), hb(2, "b", 2, 20)
	want := []store.HoldRow{
		{AuthorizationID: "a", Estimate: 100, Deadline: deadline, Listed: true,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: a4.Snapshot.Hash,
			SnapshotUsage: a4.Snapshot.Usage, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 4, Valid: true}, ReapBasis: []byte("terms"), Boot: boot},
		{AuthorizationID: "b", Estimate: 100, Deadline: deadline, Listed: true,
			SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: b2.Snapshot.Hash,
			SnapshotUsage: b2.Snapshot.Usage, RunningCharge: spanner.NullInt64{Int64: 20, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}, ReapBasis: []byte("terms"), Boot: boot}}
	if req := l.Request(); !reflect.DeepEqual(req.PutHolds, want) {
		t.Fatalf("the listed holds:\n%+v\nwant\n%+v", req.PutHolds, want)
	}
}

// TestAManifestWaitsForTheWinners: a member that loaded the lease open does
// not know the winners committed before it; a manifest waits for them, and
// a hold its chunks list that has one is not put again.
func TestAManifestWaitsForTheWinners(t *testing.T) {
	stored := loaded("open")
	stored.Lease.AppliedSeq = 1 // settle(1, "a"), committed by another member
	l, err := Load(ref, stored, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	m := manifestRec(3, digestOf(t, held...), 2)
	apply(t, l, Applied, chunkRec(2, held...))
	if got, _ := l.Apply(m, start); got != Behind {
		t.Fatalf("a manifest before the winners: %v", got)
	}
	packs := []store.Pack{{CommitVersion: 3, Winners: []store.Winner{{AuthorizationID: "a", Kind: "settle", Charge: 9,
		RecordID: "o1"}}}}
	if err := l.LoadWinners(stored.Lease, packs); err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, m)
	if req := l.Request(); len(req.PutHolds) != 1 || req.PutHolds[0].AuthorizationID != "b" || !req.PutHolds[0].Listed ||
		req.HoldsListedSeq == nil || *req.HoldsListedSeq != 3 {
		t.Fatalf("the listing: %+v", req)
	}
}

// TestAWinnerKeepsItsPendingWork: each owner terminal's winner carries what
// writing its records needs (§4.9): a settle's or a reap's full-record
// digest, a refund's or a release's boot binding, the heartbeat record a
// reap charged.
func TestAWinnerKeepsItsPendingWork(t *testing.T) {
	l := load(t, "open")
	reap := owner(3, record.Reap)
	reap.Auth, reap.Estimate, reap.Charge, reap.SnapshotSeq, reap.Digest = "c", 100, 7, 2, sum("reap c")
	release := owner(4, record.Release)
	release.Auth, release.Estimate, release.Boot = "d", 100, []byte("boot-d")
	apply(t, l, Applied, settle(1, "a", 40, 0), hb(2, "c", 1, 7), reap, release, refund(5, "b"))
	want := map[string]Work{"a": {V: 1, Estimate: 100, Digest: sum("full a")},
		"c": {V: 1, Estimate: 100, Digest: sum("reap c"), SnapshotSeq: 2},
		"d": {V: 1, Estimate: 100, Boot: []byte("boot-d")}, "b": {V: 1, Estimate: 100, Boot: boot}}
	req := l.Request()
	if len(req.Winners) != len(want) {
		t.Fatalf("the winners: %+v", req.Winners)
	}
	for _, w := range req.Winners {
		var got Work
		if err := json.Unmarshal(w.Work, &got); err != nil || !reflect.DeepEqual(got, want[w.AuthorizationID]) {
			t.Fatalf("%s's work: %s %v, want %+v", w.AuthorizationID, w.Work, err, want[w.AuthorizationID])
		}
	}
}

// TestAHandOffOutlivesAReload: the chunks a commit stored come back with a
// load, so a manifest after a takeover still finds them; the commit after
// the manifest drops them, as does the fence tick of a hand-off cut short.
func TestAHandOffOutlivesAReload(t *testing.T) {
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	l := load(t, "open")
	apply(t, l, Applied, chunkRec(1, held[0]))
	req := l.Request()
	if len(req.PutChunks) != 1 || req.PutChunks[0].Seq != 1 || req.DropChunks {
		t.Fatalf("the chunk stored: %+v", req)
	}
	// The commit lands, and another member takes the lease over.
	stored := loaded("open")
	stored.Lease.AppliedSeq, stored.Lease.CommitVersion, stored.Chunks = 1, 4, req.PutChunks
	m, err := Load(ref, stored, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := m.LoadWinners(stored.Lease, nil); err != nil {
		t.Fatal(err)
	}
	apply(t, m, Applied, chunkRec(2, held[1]), manifestRec(3, digestOf(t, held...), 1, 2))
	req = m.Request()
	if req.HoldsListedSeq == nil || *req.HoldsListedSeq != 3 || len(req.PutHolds) != 2 || !req.DropChunks ||
		len(req.PutChunks) != 0 {
		t.Fatalf("the manifest after the takeover: %+v", req)
	}
	// A hand-off the fence tick cuts short.
	draining := loaded("draining")
	draining.Lease.AppliedSeq, draining.Chunks = 1, []store.Chunk{{Seq: 1, Holds: encoded(held[:1])}}
	n, err := Load(ref, draining, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if got, err := n.Apply(tick(1, fence.Add(time.Hour)), start); err != nil || got != Applied {
		t.Fatalf("the fence tick: %v %v", got, err)
	}
	if req := n.Request(); !req.DropChunks || req.Boundary == nil {
		t.Fatalf("the fence tick's commit: %+v", req)
	}
}

// TestACheckpointsMoneyIsTheCommits: a checkpoint's return and its audit
// of the open holds' cover go to the commit, in the records' order, which
// judges them on the lease's row as it reads it (store.Checkpoint); the
// member raises no fault of its own for them.
func TestACheckpointsMoneyIsTheCommits(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, hb(1, "a", 1, 10), settle(2, "b", 950, 0),
		ckpt(3, record.CheckpointOf{Consumed: 950, Open: 1, OpenSum: 100, LatestEnd: deadline, KeyStatus: 7, Return: 900}),
		ckpt(4, record.CheckpointOf{Consumed: 950, KeyStatus: 7}))
	req := l.Request()
	if req.AuditFault != nil ||
		!reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(950, 0), store.Checkpoint(3, 900, 100)}) {
		t.Fatalf("the commit: %+v", req)
	}
	// A fault the commit stored ends the member's own.
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open", AuditFault: ptr(int64(3))}); err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, ckpt(5, record.CheckpointOf{Consumed: 1, KeyStatus: 7}))
	if req := l.Request(); req.AuditFault != nil {
		t.Fatalf("a fault after the commit's: %d", *req.AuditFault)
	}
}

func ptr[T any](v T) *T { return &v }

// TestTheFirstFaultStands: once a fault is stored, by this member's commit
// or before it loaded the lease, a later wrong checkpoint stores none.
func TestTheFirstFaultStands(t *testing.T) {
	l := load(t, "open")
	apply(t, l, Applied, settle(1, "a", 40, 0), ckpt(2, record.CheckpointOf{Consumed: 41, KeyStatus: 7}))
	if f := l.Request().AuditFault; f == nil || *f != 2 {
		t.Fatalf("the first fault: %v", f)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open"}); err != nil {
		t.Fatal(err)
	}
	apply(t, l, Applied, ckpt(3, record.CheckpointOf{Consumed: 99, KeyStatus: 7}))
	if f := l.Request().AuditFault; f != nil {
		t.Fatalf("a later fault after the first was committed: %d", *f)
	}
	stored := loaded("open")
	stored.Lease.AppliedSeq, stored.Lease.AuditOsum = 2, 40
	stored.Lease.AuditFaultSeq = spanner.NullInt64{Int64: 2, Valid: true}
	m, err := Load(ref, stored, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	apply(t, m, Applied, ckpt(3, record.CheckpointOf{Consumed: 99, KeyStatus: 7}))
	if f := m.Request().AuditFault; f != nil {
		t.Fatalf("a later fault on a lease loaded with one: %d", *f)
	}
}

// TestAHoldsRowStatesTheBootBindingTheOwnerStated: a hold the heartbeats
// alone made has on its row the boot binding its first heartbeat record
// states, the owner's statement of the authorization's; a later heartbeat
// states none and changes none, and a first that states none leaves the
// row's empty.
func TestAHoldsRowStatesTheBootBindingTheOwnerStated(t *testing.T) {
	l := load(t, "open")
	first := hb(1, "a", 1, 1)
	first.Boot = []byte("boot-1")
	apply(t, l, Applied, first, hb(2, "b", 1, 1), hb(3, "a", 2, 2))
	req := l.Request()
	got := map[string][]byte{}
	for _, h := range req.PutHolds {
		got[h.AuthorizationID] = h.Boot
	}
	if !bytes.Equal(got["a"], []byte("boot-1")) || len(got["b"]) != 0 || req.PutHolds[0].RunningCharge.Int64 != 2 {
		t.Fatalf("the holds' boot bindings: %q, %+v", got, req.PutHolds)
	}
}
