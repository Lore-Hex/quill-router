package auditor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"slices"
	"strings"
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
// stating it; and a refund row for a hold the member never saw carries none.
func TestADrainLogRefundsWorkCarriesItsHoldsBootBinding(t *testing.T) {
	l := load(t, "draining")
	first := hb(1, "a", 1, 10)
	first.Boot = boot
	second := hb(2, "b", 1, 10)
	second.Boot = boot
	apply(t, l, Applied, first, second)
	if _, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil {
		t.Fatal(err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	money := []byte(`{}`)
	for _, r := range []store.DrainRow{
		{AuthorizationID: "a", RecordID: "ra", Kind: "refund", Estimate: 100, Money: money, Cause: "unreachable"},
		{AuthorizationID: "b", RecordID: "sb", Kind: "settle", Charge: 5, Estimate: 100, Digest: sum("full sb"),
			Money: money, Cause: "past_cutoff"},
		{AuthorizationID: "c", RecordID: "rc", Kind: "refund", Estimate: 100, Money: money, Cause: "unreachable"},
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

func cloneLease(l *Lease) *Lease {
	cp := *l
	cp.onCommitted = nil
	cp.holds = make(map[string]*hold, len(l.holds))
	for k, h := range l.holds {
		hc := *h
		hc.row.SnapshotHash = slices.Clone(h.row.SnapshotHash)
		hc.row.SnapshotUsage = slices.Clone(h.row.SnapshotUsage)
		hc.row.ReapBasis = slices.Clone(h.row.ReapBasis)
		hc.row.Boot = slices.Clone(h.row.Boot)
		hc.stored.SnapshotHash = slices.Clone(h.stored.SnapshotHash)
		hc.stored.SnapshotUsage = slices.Clone(h.stored.SnapshotUsage)
		hc.stored.ReapBasis = slices.Clone(h.stored.ReapBasis)
		hc.stored.Boot = slices.Clone(h.stored.Boot)
		cp.holds[k] = &hc
	}
	cp.winners = make(map[string]bool, len(l.winners))
	for k, v := range l.winners {
		cp.winners[k] = v
	}
	cp.chunks = make(map[int64][]record.HeldHold, len(l.chunks))
	for k, v := range l.chunks {
		cp.chunks[k] = slices.Clone(v)
	}
	cp.money = slices.Clone(l.money)
	cp.won = slices.Clone(l.won)
	cp.put = make(map[string]bool, len(l.put))
	for k, v := range l.put {
		cp.put[k] = v
	}
	if l.boundary != nil {
		b := *l.boundary
		cp.boundary = &b
	}
	if l.listedSeq != nil {
		v := *l.listedSeq
		cp.listedSeq = &v
	}
	if l.fault != nil {
		v := *l.fault
		cp.fault = &v
	}
	cp.putChunks = slices.Clone(l.putChunks)
	return &cp
}

func assertLeaseUnchanged(t *testing.T, label string, before, after *Lease) {
	t.Helper()
	got := *after
	got.onCommitted = nil
	if !reflect.DeepEqual(before, &got) {
		t.Fatalf("%s mutated Lease:\nbefore: %+v\nafter:  %+v", label, before, &got)
	}
}

func assertIncrementalExact(t *testing.T, l *Lease, step string) {
	t.Helper()
	req := l.Request()
	wantPack := req.WriteBytes(-1)
	if got := l.commitBytes(); got != req.WriteBytes(l.packBytes()) || got != wantPack {
		t.Fatalf("%s: commitBytes=%d, req.WriteBytes(packBytes)=%d, req.WriteBytes(-1)=%d",
			step, got, req.WriteBytes(l.packBytes()), wantPack)
	}
	if got := l.commitMutations(); got != req.WriteMutations() {
		t.Fatalf("%s: commitMutations=%d, req.WriteMutations()=%d", step, got, req.WriteMutations())
	}
}

func TestLeaseBudgetSettersAndIncrementalAccounting(t *testing.T) {
	l := load(t, "open")
	for _, bad := range []int{0, -1, store.MaxPackBytes + 1} {
		if err := l.setMaxPackBytes(bad); err == nil {
			t.Errorf("setMaxPackBytes(%d) succeeded", bad)
		}
	}
	for _, bad := range []int{0, -1, store.MaxPackCellBytes + 1} {
		if err := l.setMaxPackCellBytes(bad); err == nil {
			t.Errorf("setMaxPackCellBytes(%d) succeeded", bad)
		}
	}
	for _, bad := range []int{0, -1, store.MaxCommitBytes + 1} {
		if err := l.setMaxCommitBytes(bad); err == nil {
			t.Errorf("setMaxCommitBytes(%d) succeeded", bad)
		}
	}
	for _, bad := range []int{0, -1, store.MaxCommitMutations + 1} {
		if err := l.setMaxCommitMutations(bad); err == nil {
			t.Errorf("setMaxCommitMutations(%d) succeeded", bad)
		}
	}
	// maxPackBytes > maxPackCellBytes rejected both ways.
	if err := l.setMaxPackCellBytes(store.MaxPackBytes - 1); err == nil {
		t.Fatal("setMaxPackCellBytes below default maxPackBytes succeeded")
	}
	if err := l.setMaxPackBytes(500); err != nil {
		t.Fatal(err)
	}
	if err := l.setMaxPackCellBytes(600); err != nil {
		t.Fatal(err)
	}
	if err := l.setMaxPackBytes(601); err == nil {
		t.Fatal("setMaxPackBytes above maxPackCellBytes succeeded")
	}
	if err := l.setMaxPackCellBytes(499); err == nil {
		t.Fatal("setMaxPackCellBytes below maxPackBytes succeeded")
	}

	// Incremental tracking matches Request().WriteBytes / WriteMutations across
	// heartbeats, replacements, terminals, checkpoints, chunks, manifest, and commit.
	ld := loaded("open")
	ld.Holds = []store.HoldRow{{
		AuthorizationID: "h0", Estimate: 100, Deadline: deadline,
		SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("h0@1"),
		SnapshotUsage: []byte(`{"tokens":1}`), RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
		SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms"),
	}}
	ld.Lease.AppliedSeq = 1
	ld.Chunks = []store.Chunk{{Seq: 1, Holds: []byte("[]")}}
	m, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	assertIncrementalExact(t, m, "initial")
	apply(t, m, Applied, hb(2, "h1", 1, 10))
	assertIncrementalExact(t, m, "hb new")
	big := hb(3, "h1", 2, 20)
	big.Snapshot.Usage = []byte(`{"tokens":200000000000}`)
	apply(t, m, Applied, big)
	assertIncrementalExact(t, m, "hb replace")
	apply(t, m, Applied, settle(4, "h1", 20, 0))
	assertIncrementalExact(t, m, "settle drops put hold")
	apply(t, m, Applied, refund(5, "h2"))
	assertIncrementalExact(t, m, "refund zero book")
	apply(t, m, Applied, settle(6, "h2", 0, 50))
	assertIncrementalExact(t, m, "dup terminal higher shortfall")
	apply(t, m, Applied, ckpt(7, record.CheckpointOf{Consumed: 20, Open: 1, OpenSum: 10, LatestEnd: deadline, KeyStatus: 7}))
	assertIncrementalExact(t, m, "ckpt zero return")
	apply(t, m, Applied, ckpt(8, record.CheckpointOf{Consumed: 20, Return: 5, KeyStatus: 7}))
	assertIncrementalExact(t, m, "ckpt return 1")
	apply(t, m, Applied, ckpt(9, record.CheckpointOf{Consumed: 20, Return: 3, KeyStatus: 7}))
	assertIncrementalExact(t, m, "ckpt return 2")
	hh := []record.HeldHold{{Auth: "h3", Estimate: 50, Deadline: deadline, Boot: boot}}
	apply(t, m, Applied, chunkRec(10, hh...))
	assertIncrementalExact(t, m, "handoff chunk")
	if err := m.LoadWinners(ld.Lease, nil); err != nil {
		t.Fatal(err)
	}
	apply(t, m, Applied, manifestRec(11, digestOf(t, hh...), 10))
	assertIncrementalExact(t, m, "manifest drops chunks and puts hold")
	if err := m.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open"}); err != nil {
		t.Fatal(err)
	}
	assertIncrementalExact(t, m, "after commit")
	if m.packBytes() != 20 || m.hasBookWrite || m.returnOps != 0 || m.putBytes != 0 || m.wonBytes != 0 || m.chunkBytes != 0 || m.winDeleteBytes != 0 {
		t.Fatalf("incremental counters not reset after commit: %+v", m)
	}
}

func TestPackBytesMatchesPersistedPackOfflineAndEmulator(t *testing.T) {
	t.Run("offline fake spanner", func(t *testing.T) {
		fake, s := newFakeAuditorStore(t)
		r1 := store.LeaseRef{Workspace: "ws-pack", LeaseID: "lease-pack"}
		addFakeLease(fake, r1, store.Lease{
			Ref:         r1,
			State:       "draining",
			Granted:     1000,
			Allocation:  1000,
			AppliedSeq:  2,
			FenceTime:   spanner.NullTime{Time: fence, Valid: true},
			BoundarySeq: spanner.NullInt64{Int64: 2, Valid: true},
		}, []fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		ld := store.Loaded{Lease: store.Lease{Ref: r1, State: "open", Granted: 1000, Allocation: 1000, FenceTime: spanner.NullTime{Time: fence, Valid: true}}}
		ld.Lease.State = "draining"
		ld.Lease.BoundarySeq = spanner.NullInt64{Int64: 2, Valid: true}
		ld.Lease.AppliedSeq = 2
		l, err := Load(r1, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := l.ApplyRow(store.DrainRow{AuthorizationID: "a1", RecordID: "d1", Kind: "reap", Charge: 10, Estimate: 10,
			Digest: sum("d1"), Money: encoded(reapMoney{Charge: 10, Estimate: 10}), Cause: "reap"}); err != nil {
			t.Fatal(err)
		}
		if err := l.ApplyRow(store.DrainRow{AuthorizationID: "a2", RecordID: "d2", Kind: "settle", Charge: 20, Estimate: 20,
			Digest: sum("d2"), Money: []byte(`{"k":"v"}`), Cause: "past_cutoff"}); err != nil {
			t.Fatal(err)
		}
		want := l.packBytes()
		req := l.Request()
		if _, _, err := s.Commit(context.Background(), []store.CommitRequest{req}); err != nil {
			t.Fatal(err)
		}
		commits := fake.Commits()
		if len(commits) != 1 {
			t.Fatalf("expected 1 commit RPC, got %d", len(commits))
		}
		found := false
		for _, mut := range commits[0].GetMutations() {
			ins := mut.GetInsert()
			if ins == nil || ins.GetTable() != "tr_lease_winners" {
				continue
			}
			for i, col := range ins.GetColumns() {
				if col == "pack" {
					raw, err := base64.StdEncoding.DecodeString(ins.GetValues()[0].GetValues()[i].GetStringValue())
					if err != nil {
						t.Fatal(err)
					}
					if len(raw) != want {
						t.Fatalf("persisted pack len = %d, l.packBytes() = %d", len(raw), want)
					}
					found = true
				}
			}
		}
		if !found {
			t.Fatal("tr_lease_winners insert mutation not found")
		}
	})

	t.Run("emulator persisted pack", func(t *testing.T) {
		f := newRuntimeFixture(t)
		ctx := context.Background()
		ld, err := f.s.Load(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		l, err := Load(f.ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		r1 := settle(1, "a1", 10, 0)
		r1.Lease = f.ref.LeaseID
		r2 := refund(2, "a2")
		r2.Lease = f.ref.LeaseID
		apply(t, l, Applied, r1, r2)
		want := l.packBytes()
		if _, _, err := f.s.Commit(ctx, []store.CommitRequest{l.Request()}); err != nil {
			t.Fatal(err)
		}
		row, err := f.db.Single().ReadRow(ctx, "tr_lease_winners",
			spanner.Key{f.ref.Workspace, f.ref.LeaseID, int64(1)}, []string{"pack"})
		if err != nil {
			t.Fatal(err)
		}
		var body []byte
		if err := row.Column(0, &body); err != nil {
			t.Fatal(err)
		}
		if len(body) != want {
			t.Fatalf("emulator tr_lease_winners.pack len = %d, l.packBytes() = %d", len(body), want)
		}
	})
}

func TestPreflightEveryKindBoundariesAndInvariants(t *testing.T) {
	reapRec := func(seq int64, auth string) record.Record {
		r := owner(seq, record.Reap)
		r.Auth, r.Estimate, r.Charge, r.Digest = auth, 100, 15, sum("reap "+auth)
		return r
	}
	releaseRec := func(seq int64, auth string) record.Record {
		r := owner(seq, record.Release)
		r.Auth, r.Estimate, r.Boot = auth, 100, boot
		return r
	}

	makeDirtyOpen := func(t *testing.T, withStoredChunks bool) *Lease {
		t.Helper()
		ld := loaded("open")
		if withStoredChunks {
			ld.Chunks = []store.Chunk{{Seq: 1, Holds: []byte("[]")}}
			ld.Lease.AppliedSeq = 1
		}
		l, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := l.LoadWinners(ld.Lease, nil); err != nil {
			t.Fatal(err)
		}
		seq := l.applied + 1
		apply(t, l, Applied, refund(seq, "seed"))
		return l
	}

	type boundaryCase struct {
		name  string
		setup func(*testing.T) (*Lease, record.Record)
	}
	cases := []boundaryCase{
		{"Heartbeat", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, hb(l.applied+1, "h1", 1, 10)
		}},
		{"Heartbeat replacing existing put", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			apply(t, l, Applied, hb(l.applied+1, "h1", 1, 10))
			return l, hb(l.applied+1, "h1", 2, 20)
		}},
		{"Settle", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, settle(l.applied+1, "s1", 10, 0)
		}},
		{"Refund", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, refund(l.applied+1, "rf1")
		}},
		{"Reap", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, reapRec(l.applied+1, "rp1")
		}},
		{"Release", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, releaseRec(l.applied+1, "rl1")
		}},
		{"Dup terminal higher shortfall", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, settle(l.applied+1, "seed", 0, 25)
		}},
		{"Dup terminal higher shortfall already booking", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			apply(t, l, Applied, settle(l.applied+1, "s1", 10, 0))
			return l, settle(l.applied+1, "s1", 0, 25)
		}},
		{"Dup terminal no shortfall rise", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, settle(l.applied+1, "seed", 0, 0)
		}},
		{"Checkpoint return 1", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, ckpt(l.applied+1, record.CheckpointOf{Return: 5, KeyStatus: 7})
		}},
		{"Checkpoint return 2", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			apply(t, l, Applied, ckpt(l.applied+1, record.CheckpointOf{Return: 5, KeyStatus: 7}))
			return l, ckpt(l.applied+1, record.CheckpointOf{Return: 3, KeyStatus: 7})
		}},
		{"Checkpoint zero return openSum", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, ckpt(l.applied+1, record.CheckpointOf{OpenSum: 50, KeyStatus: 7})
		}},
		{"Handoff", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			return l, chunkRec(l.applied+1, record.HeldHold{Auth: "h1", Estimate: 10, Deadline: deadline, Boot: boot})
		}},
		{"Manifest without storedChunks and legacy usage > 1077", func(t *testing.T) (*Lease, record.Record) {
			ld := loaded("open")
			bigUsage := []byte(`{"pad":"` + strings.Repeat("x", 1500) + `"}`)
			ld.Holds = []store.HoldRow{{
				AuthorizationID: "h1", Estimate: 10, Deadline: deadline,
				SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: sum("h1@2"),
				SnapshotUsage: bigUsage, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
				SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}, ReapBasis: []byte("terms"),
			}}
			ld.Lease.AppliedSeq = 2
			l, err := Load(ref, ld, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if err := l.LoadWinners(ld.Lease, nil); err != nil {
				t.Fatal(err)
			}
			hh := []record.HeldHold{{Auth: "h1", Estimate: 10, Deadline: deadline, Boot: boot}}
			apply(t, l, Applied, chunkRec(3, hh...))
			return l, manifestRec(4, digestOf(t, hh...), 3)
		}},
		{"Manifest with storedChunks", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, true)
			hh := []record.HeldHold{{Auth: "h1", Estimate: 10, Deadline: deadline, Boot: boot}}
			apply(t, l, Applied, chunkRec(l.applied+1, hh...))
			return l, manifestRec(l.applied+1, digestOf(t, hh...), l.applied)
		}},
		{"Fence tick with storedChunks", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, true)
			if err := l.Drained(loaded("draining").Lease); err != nil {
				t.Fatal(err)
			}
			return l, tick(1, fence.Add(2*time.Second))
		}},
		{"Fence tick without storedChunks", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, false)
			if err := l.Drained(loaded("draining").Lease); err != nil {
				t.Fatal(err)
			}
			return l, tick(1, fence.Add(2*time.Second))
		}},
		{"Non-fence tick", func(t *testing.T) (*Lease, record.Record) {
			l := makeDirtyOpen(t, true)
			if err := l.Drained(loaded("draining").Lease); err != nil {
				t.Fatal(err)
			}
			return l, tick(1, fence.Add(time.Second))
		}},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			probe, r := tc.setup(t)
			cost, err := probe.recordCost(r)
			if err != nil {
				t.Fatal(err)
			}
			if cost == (itemCost{}) {
				// Zero-cost record succeeds even on an already-full or solo-oversized lease.
				l, r := tc.setup(t)
				l.maxCommitBytes = 1
				l.maxCommitMutations = 1
				beforeB, beforeM := l.commitBytes(), l.commitMutations()
				out, err := l.Apply(r, start)
				if err != nil || out != Applied {
					t.Fatalf("zero-cost Apply = (%v, %v), want (Applied, nil)", out, err)
				}
				if l.commitBytes() > beforeB || l.commitMutations() > beforeM {
					t.Fatalf("zero-cost increased estimate: bytes %d->%d mut %d->%d",
						beforeB, l.commitBytes(), beforeM, l.commitMutations())
				}
				return
			}
			// Bytes exact & -1.
			if cost.bytes > 0 {
				l, r := tc.setup(t)
				exact := l.commitBytes() + cost.bytes
				if l.commitMutations()+cost.mutations > l.maxCommitMutations ||
					(cost.packBytes > 0 && l.packBytes()+1+cost.packBytes > l.maxPackBytes) {
					t.Fatalf("bytes precondition: other cap also exceeded")
				}
				if err := l.setMaxCommitBytes(exact - 1); err != nil {
					t.Fatal(err)
				}
				snap := cloneLease(l)
				if out, err := l.Apply(r, start); err != nil || out != Full {
					t.Fatalf("bytes-1: got (%v, %v), want (Full, nil)", out, err)
				}
				assertLeaseUnchanged(t, tc.name+" bytes-1", snap, l)
				if err := l.setMaxCommitBytes(exact); err != nil {
					t.Fatal(err)
				}
				if out, err := l.Apply(r, start); err != nil || out != Applied {
					t.Fatalf("bytes exact: got (%v, %v), want (Applied, nil)", out, err)
				}
				if l.commitBytes() > l.maxCommitBytes || l.commitMutations() > l.maxCommitMutations {
					t.Fatalf("bytes exact exceeded cap after accept: %d/%d %d/%d",
						l.commitBytes(), l.maxCommitBytes, l.commitMutations(), l.maxCommitMutations)
				}
				assertIncrementalExact(t, l, tc.name+" bytes exact")
			}
			// Mutations exact & -1.
			if cost.mutations > 0 {
				l, r := tc.setup(t)
				exact := l.commitMutations() + cost.mutations
				if l.commitBytes()+cost.bytes > l.maxCommitBytes ||
					(cost.packBytes > 0 && l.packBytes()+1+cost.packBytes > l.maxPackBytes) {
					t.Fatalf("mut precondition: other cap also exceeded")
				}
				if err := l.setMaxCommitMutations(exact - 1); err != nil {
					t.Fatal(err)
				}
				snap := cloneLease(l)
				if out, err := l.Apply(r, start); err != nil || out != Full {
					t.Fatalf("mut-1: got (%v, %v), want (Full, nil)", out, err)
				}
				assertLeaseUnchanged(t, tc.name+" mut-1", snap, l)
				if err := l.setMaxCommitMutations(exact); err != nil {
					t.Fatal(err)
				}
				if out, err := l.Apply(r, start); err != nil || out != Applied {
					t.Fatalf("mut exact: got (%v, %v), want (Applied, nil)", out, err)
				}
				if l.commitBytes() > l.maxCommitBytes || l.commitMutations() > l.maxCommitMutations {
					t.Fatalf("mut exact exceeded cap after accept")
				}
				assertIncrementalExact(t, l, tc.name+" mut exact")
			}
			// Pack bytes exact & -1 (when already 1 winner).
			if cost.packBytes > 0 {
				l, r := tc.setup(t)
				exact := l.packBytes() + 1 + cost.packBytes
				if l.commitBytes()+cost.bytes > l.maxCommitBytes || l.commitMutations()+cost.mutations > l.maxCommitMutations {
					t.Fatalf("pack precondition: other cap also exceeded")
				}
				if err := l.setMaxPackBytes(exact - 1); err != nil {
					t.Fatal(err)
				}
				snap := cloneLease(l)
				if out, err := l.Apply(r, start); err != nil || out != Full {
					t.Fatalf("pack-1: got (%v, %v), want (Full, nil)", out, err)
				}
				assertLeaseUnchanged(t, tc.name+" pack-1", snap, l)
				if err := l.setMaxPackBytes(exact); err != nil {
					t.Fatal(err)
				}
				if out, err := l.Apply(r, start); err != nil || out != Applied {
					t.Fatalf("pack exact: got (%v, %v), want (Applied, nil)", out, err)
				}
				assertIncrementalExact(t, l, tc.name+" pack exact")

				// Pack cell limit exact & -1 (dirty: ErrWinnerTooLarge vs Full; clean: ErrWinnerTooLarge vs Applied).
				l2, r2 := tc.setup(t)
				cellExact := emptyPackBytes + cost.packBytes
				if err := l2.setMaxPackBytes(cellExact - 1); err != nil {
					t.Fatal(err)
				}
				if err := l2.setMaxPackCellBytes(cellExact - 1); err != nil {
					t.Fatal(err)
				}
				snap2 := cloneLease(l2)
				if _, err := l2.Apply(r2, start); !errors.Is(err, ErrWinnerTooLarge) {
					t.Fatalf("dirty cell-1: got %v, want ErrWinnerTooLarge", err)
				}
				assertLeaseUnchanged(t, tc.name+" dirty cell-1", snap2, l2)
				if err := l2.setMaxPackCellBytes(cellExact); err != nil {
					t.Fatal(err)
				}
				snap2eq := cloneLease(l2)
				if out, err := l2.Apply(r2, start); err != nil || out != Full {
					t.Fatalf("dirty cell exact: got (%v, %v), want (Full, nil)", out, err)
				}
				assertLeaseUnchanged(t, tc.name+" dirty cell exact", snap2eq, l2)

				lClean := load(t, "open")
				if err := lClean.LoadWinners(loaded("open").Lease, nil); err != nil {
					t.Fatal(err)
				}
				rClean := r2
				rClean.Seq = 1
				cleanCost, err := lClean.recordCost(rClean)
				if err != nil {
					t.Fatal(err)
				}
				cleanCellExact := emptyPackBytes + cleanCost.packBytes
				if err := lClean.setMaxPackBytes(cleanCellExact - 1); err != nil {
					t.Fatal(err)
				}
				if err := lClean.setMaxPackCellBytes(cleanCellExact - 1); err != nil {
					t.Fatal(err)
				}
				if err := lClean.setMaxCommitBytes(1); err != nil {
					t.Fatal(err)
				}
				if err := lClean.setMaxCommitMutations(1); err != nil {
					t.Fatal(err)
				}
				snapClean := cloneLease(lClean)
				if _, err := lClean.Apply(rClean, start); !errors.Is(err, ErrWinnerTooLarge) {
					t.Fatalf("clean cell-1: got %v, want ErrWinnerTooLarge", err)
				}
				assertLeaseUnchanged(t, tc.name+" clean cell-1", snapClean, lClean)
				if err := lClean.setMaxPackCellBytes(cleanCellExact); err != nil {
					t.Fatal(err)
				}
				if out, err := lClean.Apply(rClean, start); err != nil || out != Applied {
					t.Fatalf("clean cell exact: got (%v, %v), want (Applied, nil)", out, err)
				}
				assertIncrementalExact(t, lClean, tc.name+" clean cell exact")
			}
			// Solo oversized dirty lease rejects nonzero-cost items on byte-only or mutation-only overflow.
			lo, ro := tc.setup(t)
			lo.maxCommitBytes = lo.commitBytes() - 1
			if lo.commitMutations()+cost.mutations > lo.maxCommitMutations {
				t.Fatalf("solo-oversized byte precondition: mutations also exceeded")
			}
			snapO := cloneLease(lo)
			if out, err := lo.Apply(ro, start); err != nil || out != Full {
				t.Fatalf("solo-oversized bytes nonzero: got (%v, %v), want (Full, nil)", out, err)
			}
			assertLeaseUnchanged(t, tc.name+" solo-oversized bytes", snapO, lo)

			loM, roM := tc.setup(t)
			loM.maxCommitMutations = loM.commitMutations() - 1
			if loM.commitBytes()+cost.bytes > loM.maxCommitBytes {
				t.Fatalf("solo-oversized mut precondition: bytes also exceeded")
			}
			snapOM := cloneLease(loM)
			if out, err := loM.Apply(roM, start); err != nil || out != Full {
				t.Fatalf("solo-oversized mut nonzero: got (%v, %v), want (Full, nil)", out, err)
			}
			assertLeaseUnchanged(t, tc.name+" solo-oversized mut", snapOM, loM)
		})
	}

	// Clean lease allows single winner in (maxPackBytes, maxPackCellBytes] and
	// single record > maxCommitBytes / maxCommitMutations, while rejecting > maxPackCellBytes.
	clean := load(t, "open")
	r := settle(1, "solo", 10, 0)
	c, err := clean.recordCost(r)
	if err != nil {
		t.Fatal(err)
	}
	if err := clean.setMaxPackBytes(emptyPackBytes + c.packBytes - 1); err != nil {
		t.Fatal(err)
	}
	if err := clean.setMaxPackCellBytes(emptyPackBytes + c.packBytes); err != nil {
		t.Fatal(err)
	}
	if err := clean.setMaxCommitBytes(1); err != nil {
		t.Fatal(err)
	}
	if err := clean.setMaxCommitMutations(1); err != nil {
		t.Fatal(err)
	}
	if out, err := clean.Apply(r, start); err != nil || out != Applied {
		t.Fatalf("clean solo over soft caps: got (%v, %v), want (Applied, nil)", out, err)
	}

	cleanTooBig := load(t, "open")
	if err := cleanTooBig.setMaxPackBytes(emptyPackBytes + c.packBytes - 1); err != nil {
		t.Fatal(err)
	}
	if err := cleanTooBig.setMaxPackCellBytes(emptyPackBytes + c.packBytes - 1); err != nil {
		t.Fatal(err)
	}
	snapTB := cloneLease(cleanTooBig)
	if _, err := cleanTooBig.Apply(r, start); !errors.Is(err, ErrWinnerTooLarge) {
		t.Fatalf("clean over cell cap: got %v, want ErrWinnerTooLarge", err)
	}
	assertLeaseUnchanged(t, "clean over cell cap", snapTB, cleanTooBig)

	// DrainRow exact boundaries + duplicate + 8 MiB Money against real store.MaxPackCellBytes.
	makeDraining := func(t *testing.T) *Lease {
		t.Helper()
		ld := loaded("draining")
		ld.Lease.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
		ld.Lease.AppliedSeq = 1
		l, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := l.ApplyRow(store.DrainRow{AuthorizationID: "d0", RecordID: "rd0", Kind: "refund",
			Estimate: 10, Money: []byte(`{}`), Cause: "c"}); err != nil {
			t.Fatal(err)
		}
		return l
	}
	row := store.DrainRow{AuthorizationID: "d1", RecordID: "rd1", Kind: "settle", Charge: 5,
		Estimate: 10, Digest: sum("rd1"), Money: []byte(`{}`), Cause: "past_cutoff"}
	probe := makeDraining(t)
	dc := probe.drainRowCost(row)
	// Bytes.
	ld1 := makeDraining(t)
	if err := ld1.setMaxCommitBytes(ld1.commitBytes() + dc.bytes - 1); err != nil {
		t.Fatal(err)
	}
	snapD1 := cloneLease(ld1)
	if err := ld1.ApplyRow(row); !errors.Is(err, ErrPackFull) {
		t.Fatalf("drain bytes-1: %v", err)
	}
	assertLeaseUnchanged(t, "drain bytes-1", snapD1, ld1)
	if err := ld1.setMaxCommitBytes(ld1.commitBytes() + dc.bytes); err != nil {
		t.Fatal(err)
	}
	if err := ld1.ApplyRow(row); err != nil {
		t.Fatalf("drain bytes exact: %v", err)
	}
	// Duplicate DrainRow succeeds even when full.
	ld1.maxCommitBytes = 1
	if err := ld1.ApplyRow(row); err != nil {
		t.Fatalf("duplicate drain row: %v", err)
	}
	// Mutations.
	ld2 := makeDraining(t)
	if err := ld2.setMaxCommitMutations(ld2.commitMutations() + dc.mutations - 1); err != nil {
		t.Fatal(err)
	}
	if ld2.commitBytes()+dc.bytes > ld2.maxCommitBytes || ld2.packBytes()+1+dc.packBytes > ld2.maxPackBytes {
		t.Fatal("drain mut precondition: other cap also exceeded")
	}
	snapD2 := cloneLease(ld2)
	if err := ld2.ApplyRow(row); !errors.Is(err, ErrPackFull) {
		t.Fatalf("drain mut-1: %v", err)
	}
	assertLeaseUnchanged(t, "drain mut-1", snapD2, ld2)
	if err := ld2.setMaxCommitMutations(ld2.commitMutations() + dc.mutations); err != nil {
		t.Fatal(err)
	}
	if err := ld2.ApplyRow(row); err != nil {
		t.Fatalf("drain mut exact: %v", err)
	}
	assertIncrementalExact(t, ld2, "drain mut exact")
	// Pack bytes.
	ld3 := makeDraining(t)
	if err := ld3.setMaxPackBytes(ld3.packBytes() + 1 + dc.packBytes - 1); err != nil {
		t.Fatal(err)
	}
	if ld3.commitBytes()+dc.bytes > ld3.maxCommitBytes || ld3.commitMutations()+dc.mutations > ld3.maxCommitMutations {
		t.Fatal("drain pack precondition: other cap also exceeded")
	}
	snapD3 := cloneLease(ld3)
	if err := ld3.ApplyRow(row); !errors.Is(err, ErrPackFull) {
		t.Fatalf("drain pack-1: %v", err)
	}
	assertLeaseUnchanged(t, "drain pack-1", snapD3, ld3)
	if err := ld3.setMaxPackBytes(ld3.packBytes() + 1 + dc.packBytes); err != nil {
		t.Fatal(err)
	}
	if err := ld3.ApplyRow(row); err != nil {
		t.Fatalf("drain pack exact: %v", err)
	}
	assertIncrementalExact(t, ld3, "drain pack exact")
	// Pack cell limit exact & -1 on draining lease (dirty and clean).
	dCellExact := emptyPackBytes + dc.packBytes
	ld4 := makeDraining(t)
	if err := ld4.setMaxPackBytes(dCellExact - 1); err != nil {
		t.Fatal(err)
	}
	if err := ld4.setMaxPackCellBytes(dCellExact - 1); err != nil {
		t.Fatal(err)
	}
	snapD4 := cloneLease(ld4)
	if err := ld4.ApplyRow(row); !errors.Is(err, ErrWinnerTooLarge) {
		t.Fatalf("drain dirty cell-1: %v, want ErrWinnerTooLarge", err)
	}
	assertLeaseUnchanged(t, "drain dirty cell-1", snapD4, ld4)
	if err := ld4.setMaxPackCellBytes(dCellExact); err != nil {
		t.Fatal(err)
	}
	snapD4eq := cloneLease(ld4)
	if err := ld4.ApplyRow(row); !errors.Is(err, ErrPackFull) {
		t.Fatalf("drain dirty cell exact: %v, want ErrPackFull", err)
	}
	assertLeaseUnchanged(t, "drain dirty cell exact", snapD4eq, ld4)
	ld4cRaw := loaded("draining")
	ld4cRaw.Lease.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
	ld4cRaw.Lease.AppliedSeq = 1
	ld4c, err := Load(ref, ld4cRaw, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := ld4c.setMaxPackBytes(dCellExact - 1); err != nil {
		t.Fatal(err)
	}
	if err := ld4c.setMaxPackCellBytes(dCellExact - 1); err != nil {
		t.Fatal(err)
	}
	if err := ld4c.setMaxCommitBytes(1); err != nil {
		t.Fatal(err)
	}
	if err := ld4c.setMaxCommitMutations(1); err != nil {
		t.Fatal(err)
	}
	snapD4c := cloneLease(ld4c)
	if err := ld4c.ApplyRow(row); !errors.Is(err, ErrWinnerTooLarge) {
		t.Fatalf("drain clean cell-1: %v, want ErrWinnerTooLarge", err)
	}
	assertLeaseUnchanged(t, "drain clean cell-1", snapD4c, ld4c)
	if err := ld4c.setMaxPackCellBytes(dCellExact); err != nil {
		t.Fatal(err)
	}
	if err := ld4c.ApplyRow(row); err != nil {
		t.Fatalf("drain clean cell exact: %v", err)
	}
	assertIncrementalExact(t, ld4c, "drain clean cell exact")
	// Real 8 MiB Money on clean draining lease exceeds 10 MiB after base64 expansion.
	ldRaw := loaded("draining")
	ldRaw.Lease.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
	ldRaw.Lease.AppliedSeq = 1
	l8, err := Load(ref, ldRaw, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	bigRow := store.DrainRow{AuthorizationID: "huge", RecordID: "rhuge", Kind: "settle", Charge: 1,
		Estimate: 1, Digest: sum("rhuge"), Money: make([]byte, 8<<20), Cause: "c"}
	snap8 := cloneLease(l8)
	if err := l8.ApplyRow(bigRow); !errors.Is(err, ErrWinnerTooLarge) {
		t.Fatalf("8 MiB drain row: %v, want ErrWinnerTooLarge", err)
	}
	assertLeaseUnchanged(t, "8 MiB drain row", snap8, l8)
	// And with a prior prefix, prefix stays intact.
	if err := l8.ApplyRow(row); err != nil {
		t.Fatal(err)
	}
	snap8p := cloneLease(l8)
	if err := l8.ApplyRow(bigRow); !errors.Is(err, ErrWinnerTooLarge) {
		t.Fatalf("8 MiB drain row with prefix: %v, want ErrWinnerTooLarge", err)
	}
	assertLeaseUnchanged(t, "8 MiB drain row with prefix", snap8p, l8)

	// Ordering guards run before preflight, and nil bodies / unknown kinds error without mutation.
	lg := makeDirtyOpen(t, false)
	lg.maxCommitBytes = 1
	lg.maxCommitMutations = 1
	if out, err := lg.Apply(settle(1, "dup", 1, 0), start); err != nil || out != Skipped {
		t.Fatalf("skipped before preflight: (%v, %v)", out, err)
	}
	if out, err := lg.Apply(settle(lg.applied+5, "gap", 1, 0), start); err != nil || out != Gap {
		t.Fatalf("gap before preflight: (%v, %v)", out, err)
	}
	for _, bad := range []record.Record{
		owner(lg.applied+1, record.Heartbeat),
		owner(lg.applied+1, record.Checkpoint),
		owner(lg.applied+1, record.Manifest),
		owner(lg.applied+1, "mystery"),
	} {
		snap := cloneLease(lg)
		if _, err := lg.Apply(bad, start); err == nil {
			t.Fatalf("expected error for %+v", bad)
		}
		assertLeaseUnchanged(t, string(bad.Kind), snap, lg)
	}
	// Preflight mutation-only and byte-only overflow checks using SatAdd.
	ls := makeDirtyOpen(t, false)
	ls.returnOps = math.MaxInt / 33
	ls.maxCommitBytes = math.MaxInt
	ls.maxCommitMutations = math.MaxInt - 1
	if ls.commitBytes() > ls.maxCommitBytes {
		t.Fatal("mutation saturation precondition: bytes exceeded")
	}
	snapLS := cloneLease(ls)
	if err := ls.preflight(itemCost{mutations: 33}); !errors.Is(err, ErrPackFull) {
		t.Fatalf("mutation saturation preflight = %v, want ErrPackFull", err)
	}
	assertLeaseUnchanged(t, "mutation saturation", snapLS, ls)

	lsB := makeDirtyOpen(t, false)
	lsB.wonBytes = (math.MaxInt/2 + 10000) * 3 / 4
	lsB.maxCommitBytes = math.MaxInt - 1
	lsB.maxCommitMutations = math.MaxInt
	if lsB.commitBytes() <= math.MaxInt/2 || lsB.commitBytes() > lsB.maxCommitBytes || lsB.commitMutations() > lsB.maxCommitMutations {
		t.Fatalf("byte saturation precondition: bytes=%d mut=%d", lsB.commitBytes(), lsB.commitMutations())
	}
	snapLSB := cloneLease(lsB)
	if err := lsB.preflight(itemCost{bytes: math.MaxInt/2 + 10000}); !errors.Is(err, ErrPackFull) {
		t.Fatalf("byte saturation preflight = %v, want ErrPackFull", err)
	}
	assertLeaseUnchanged(t, "byte saturation", snapLSB, lsB)
}

func TestChangedHoldsOnlyAndHoldRowEqual(t *testing.T) {
	plusTwo := time.FixedZone("UTC+2", 2*3600)
	base := store.HoldRow{
		AuthorizationID:  "a1",
		Estimate:         100,
		Ceiling:          spanner.NullInt64{Int64: 200, Valid: true},
		Deadline:         deadline,
		Listed:           true,
		SnapshotSeq:      spanner.NullInt64{Int64: 1, Valid: true},
		SnapshotHash:     sum("h"),
		SnapshotUsage:    []byte(`{"tokens":1}`),
		RunningCharge:    spanner.NullInt64{Int64: 10, Valid: true},
		SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
		ReapBasis:        []byte("terms"),
		Boot:             []byte("boot"),
	}
	sameInstant := base
	sameInstant.Deadline = deadline.In(plusTwo)
	if !holdRowEqual(base, sameInstant) {
		t.Fatal("holdRowEqual should use Deadline.Equal across locations")
	}
	// nil vs empty slice for all four byte fields.
	for _, field := range []string{"hash", "usage", "basis", "boot"} {
		a, b := base, base
		switch field {
		case "hash":
			a.SnapshotHash, b.SnapshotHash = nil, []byte{}
		case "usage":
			a.SnapshotUsage, b.SnapshotUsage = nil, []byte{}
		case "basis":
			a.ReapBasis, b.ReapBasis = nil, []byte{}
		case "boot":
			a.Boot, b.Boot = nil, []byte{}
		}
		if holdRowEqual(a, b) {
			t.Fatalf("holdRowEqual treated nil == []byte{} for %s", field)
		}
	}

	// Unchanged already-stored hold omitted from PutHolds; unlisted lease first
	// manifest sets HoldsListedSeq even when len(PutHolds) == 0; later manifest
	// on already-listed lease emits HoldsListedSeq == nil.
	ld := loaded("open")
	ld.Holds = []store.HoldRow{sameInstant}
	ld.Lease.AppliedSeq = 1
	l, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := l.LoadWinners(ld.Lease, nil); err != nil {
		t.Fatal(err)
	}
	hh := []record.HeldHold{{
		Auth: "a1", Estimate: 100, Ceiling: 200, Deadline: deadline,
		SnapshotSeq: 1, Basis: []byte("terms"), Boot: []byte("boot"),
		Snapshot: &record.Snapshot{GatewaySeq: 1, Hash: sum("h"), Usage: []byte(`{"tokens":1}`),
			Running: 10, Deadline: deadline},
	}}
	apply(t, l, Applied, chunkRec(2, hh...), manifestRec(3, digestOf(t, hh...), 2))
	req := l.Request()
	if len(req.PutHolds) != 0 {
		t.Fatalf("unchanged hold emitted: %+v", req.PutHolds)
	}
	if req.HoldsListedSeq == nil || *req.HoldsListedSeq != 3 {
		t.Fatalf("HoldsListedSeq = %v, want 3", req.HoldsListedSeq)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open"}); err != nil {
		t.Fatal(err)
	}
	// Already listed: later final checkpoint omits HoldsListedSeq.
	apply(t, l, Applied, ckpt(4, record.CheckpointOf{Final: true, KeyStatus: 7}))
	if req := l.Request(); req.HoldsListedSeq != nil {
		t.Fatalf("already-listed lease emitted HoldsListedSeq = %d", *req.HoldsListedSeq)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 5, State: "open"}); err != nil {
		t.Fatal(err)
	}

	// Newer snapshot emitted; refusal leaves stored and put intact.
	apply(t, l, Applied, hb(5, "a1", 2, 20))
	if req := l.Request(); len(req.PutHolds) != 1 || req.PutHolds[0].SnapshotSeq.Int64 != 2 {
		t.Fatalf("newer snapshot PutHolds = %+v", req.PutHolds)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, Refused: store.RefusedVersion}); !errors.Is(err, ErrReread) {
		t.Fatalf("refused Committed = %v", err)
	}
	if !l.put["a1"] || l.holds["a1"].stored.SnapshotSeq.Int64 != 1 {
		t.Fatal("refused Committed altered put or stored")
	}
	// Accepted commit updates stored so a matching manifest omits it.
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 6, State: "open"}); err != nil {
		t.Fatal(err)
	}
	if l.holds["a1"].stored.SnapshotSeq.Int64 != 2 || !l.holds["a1"].hasStored {
		t.Fatal("accepted Committed did not update stored")
	}

	// Listed: false -> true still emitted by manifest.
	ld2 := loaded("open")
	unlisted := base
	unlisted.Listed = false
	ld2.Holds = []store.HoldRow{unlisted}
	ld2.Lease.AppliedSeq = 1
	l2, err := Load(ref, ld2, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := l2.LoadWinners(ld2.Lease, nil); err != nil {
		t.Fatal(err)
	}
	apply(t, l2, Applied, chunkRec(2, hh...), manifestRec(3, digestOf(t, hh...), 2))
	if req := l2.Request(); len(req.PutHolds) != 1 || !req.PutHolds[0].Listed {
		t.Fatalf("Listed false->true PutHolds = %+v", req.PutHolds)
	}

	// SnapshotUsage change and explicit clearing (Ceiling cleared) emitted.
	hChanged := slices.Clone(hh)
	hChanged[0].Snapshot = &record.Snapshot{GatewaySeq: 2, Hash: sum("h2"), Usage: []byte(`{"tokens":99}`),
		Running: 10, Deadline: deadline}
	hChanged[0].SnapshotSeq = 2
	hChanged[0].Ceiling = 0
	ld3 := loaded("open")
	ld3.Holds = []store.HoldRow{sameInstant}
	ld3.Lease.AppliedSeq = 2
	l3, err := Load(ref, ld3, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := l3.LoadWinners(ld3.Lease, nil); err != nil {
		t.Fatal(err)
	}
	apply(t, l3, Applied, chunkRec(3, hChanged...), manifestRec(4, digestOf(t, hChanged...), 3))
	if req := l3.Request(); len(req.PutHolds) != 1 || req.PutHolds[0].Ceiling.Valid || string(req.PutHolds[0].SnapshotUsage) != `{"tokens":99}` {
		t.Fatalf("changed usage/cleared ceiling PutHolds = %+v", req.PutHolds)
	}

	// Heartbeat reverting a dirty hold back to stored removes it from l.put.
	l4, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	apply(t, l4, Applied, hb(2, "a1", 2, 20))
	if !l4.put["a1"] {
		t.Fatal("expected a1 in l.put after change")
	}
	l4.holds["a1"].stored = l4.holds["a1"].row
	l4.syncPut("a1", l4.holds["a1"])
	if l4.put["a1"] || l4.putBytes != 0 {
		t.Fatalf("expected a1 removed from l.put, put=%v putBytes=%d", l4.put, l4.putBytes)
	}
}
