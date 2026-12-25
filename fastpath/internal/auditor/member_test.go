package auditor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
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
	// A later fence tick leaves the stored boundary unchanged, before and after commit.
	if got, err := l.Apply(tick(3, fence.Add(3*time.Second)), published.Add(time.Second)); err != nil || got != Applied {
		t.Fatalf("a later fence tick before commit: %v %v", got, err)
	}
	if req := l.Request(); req.Boundary == nil || *req.Boundary != (store.Boundary{S: 2, T: published}) {
		t.Fatalf("a later fence tick moved S before commit: %+v", req)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	if got, err := l.Apply(tick(4, fence.Add(4*time.Second)), published.Add(2*time.Second)); err != nil || got != Applied {
		t.Fatalf("a later fence tick after commit: %v %v", got, err)
	}
	if req := l.Request(); l.Dirty() || req.Boundary != nil {
		t.Fatalf("a later fence tick after commit set a new boundary: dirty=%v boundary=%+v", l.Dirty(), req.Boundary)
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
			Digest: sum("d1"), Money: encoded(reapMoney{Charge: 10, Estimate: 10}), Cause: "reap",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}}); err != nil {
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

type captureReapStore struct {
	Store
	rows []store.ReapRow
}

func (c *captureReapStore) Reap(_ context.Context, _ store.LeaseRef, _ int64, _ time.Time, r store.ReapRow) (store.Refusal, time.Time, error) {
	c.rows = append(c.rows, r)
	return "", start.Add(time.Minute), nil
}

func mustEncodeUsage(t *testing.T, s *record.Snapshot) []byte {
	t.Helper()
	b, err := record.EncodeHoldUsage(s)
	if err != nil {
		t.Fatalf("EncodeHoldUsage: %v", err)
	}
	return b
}

func maxCountsValue() *record.Counts {
	return &record.Counts{
		CacheCreationInputTokens: math.MaxInt64,
		CacheReadInputTokens:     math.MaxInt64,
		InputTokens:              math.MaxInt64,
		OutputTokens:             math.MaxInt64,
		PriceTierInputTokens:     math.MaxInt64,
		ReasoningTokens:          math.MaxInt64,
	}
}

func sampleCounts(in, out int64) *record.Counts {
	return &record.Counts{
		CacheCreationInputTokens: 1,
		CacheReadInputTokens:     2,
		InputTokens:              in,
		OutputTokens:             out,
		PriceTierInputTokens:     3,
		ReasoningTokens:          4,
	}
}

func TestBaselineAuditorByteIdentical(t *testing.T) {
	type reapFix struct {
		Body         string `json:"body"`
		DigestHex    string `json:"digest_hex"`
		RowDigestHex string `json:"row_digest_hex"`
		RowMoney     string `json:"row_money"`
		RowCharge    int64  `json:"row_charge"`
		RowOwnerSeq  int64  `json:"row_owner_seq"`
	}
	type holdFix struct {
		RowJSON        string `json:"row_json"`
		UsageHex       string `json:"usage_hex"`
		UsageNil       bool   `json:"usage_nil"`
		WriteBytes     int    `json:"write_bytes"`
		WriteMutations int    `json:"write_mutations"`
	}
	type winnerFix struct {
		WinnerJSON string `json:"winner_json"`
		WorkJSON   string `json:"work_json"`
	}
	type doc struct {
		Version     int                  `json:"version"`
		Holds       map[string]holdFix   `json:"holds"`
		Chunks      map[string]string    `json:"chunks"`
		Winners     map[string]winnerFix `json:"winners"`
		ReapRecords map[string]reapFix   `json:"reap_records"`
	}

	raw, err := os.ReadFile(filepath.Join("testdata", "baseline_auditor_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var want doc
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	if want.Version != 1 || len(want.Holds) != 6 || len(want.Chunks) != 1 || len(want.Winners) != 9 || len(want.ReapRecords) != 5 {
		t.Fatalf("unexpected baseline fixture shape: v=%d holds=%d chunks=%d winners=%d reaps=%d",
			want.Version, len(want.Holds), len(want.Chunks), len(want.Winners), len(want.ReapRecords))
	}

	got := doc{
		Version:     1,
		Holds:       map[string]holdFix{},
		Chunks:      map[string]string{},
		Winners:     map[string]winnerFix{},
		ReapRecords: map[string]reapFix{},
	}
	saveHold := func(name string, req store.CommitRequest, h store.HoldRow) {
		got.Holds[name] = holdFix{
			RowJSON:        string(encoded(h)),
			UsageHex:       hex.EncodeToString(h.SnapshotUsage),
			UsageNil:       h.SnapshotUsage == nil,
			WriteBytes:     req.WriteBytes(-1),
			WriteMutations: req.WriteMutations(),
		}
	}
	saveWinner := func(name string, w store.Winner) {
		got.Winners[name] = winnerFix{
			WinnerJSON: string(encoded(w)),
			WorkJSON:   string(w.Work),
		}
	}

	l1 := load(t, "open")
	h1 := hb(1, "a", 1, 10)
	h1.Boot = boot
	apply(t, l1, Applied, h1)
	saveHold("hb_first_tokens", l1.Request(), l1.Request().PutHolds[0])

	apply(t, l1, Applied, hb(2, "a", 2, 20))
	saveHold("hb_second_tokens", l1.Request(), l1.Request().PutHolds[0])

	lCeil := load(t, "open")
	hc := hb(1, "a", 1, 150)
	hc.Ceiling = 200
	hc.Basis = []byte(`{"model":"m"}`)
	hc.Snapshot.Usage = []byte(`{"out":40}`)
	hc.Snapshot.ReapDeadline = deadline.Add(2 * time.Minute)
	apply(t, lCeil, Applied, hc)
	saveHold("hb_first_legacy_out_ceil_floor", lCeil.Request(), lCeil.Request().PutHolds[0])

	ldMan := loaded("open")
	ldMan.Lease.AppliedSeq = 1
	lMan, err := Load(ref, ldMan, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := lMan.LoadWinners(ldMan.Lease, nil); err != nil {
		t.Fatal(err)
	}
	heldHolds := []record.HeldHold{
		{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 100, Deadline: deadline, Boot: boot, SnapshotSeq: 1, Basis: []byte("terms"),
			Snapshot: &record.Snapshot{GatewaySeq: 1, Hash: sum("b@1"), Usage: []byte(`{"out":40}`), Running: 10, Deadline: deadline}},
	}
	apply(t, lMan, Applied, chunkRec(2, heldHolds...))
	got.Chunks["handoff_legacy"] = string(lMan.Request().PutChunks[0].Holds)
	apply(t, lMan, Applied, manifestRec(3, digestOf(t, heldHolds...), 2))
	reqMan := lMan.Request()
	saveHold("manifest_no_snap", reqMan, reqMan.PutHolds[0])
	saveHold("manifest_with_snap", reqMan, reqMan.PutHolds[1])

	lMerge := load(t, "open")
	if err := lMerge.LoadWinners(loaded("open").Lease, nil); err != nil {
		t.Fatal(err)
	}
	bHeld := []record.HeldHold{heldHolds[1]}
	apply(t, lMerge, Applied, hb(1, "b", 1, 10), hb(2, "b", 2, 20), chunkRec(3, bHeld...), manifestRec(4, digestOf(t, bHeld...), 3))
	saveHold("manifest_merge_newer_existing", lMerge.Request(), lMerge.Request().PutHolds[0])

	lWin := load(t, "open")
	reapLegacy := owner(5, record.Reap)
	reapLegacy.Auth, reapLegacy.Estimate, reapLegacy.Charge, reapLegacy.SnapshotSeq, reapLegacy.Digest = "c", 100, 10, 4, sum("reap c")
	hbZero := hb(6, "d", 1, 0)
	hbZero.Snapshot.Usage = []byte(`{"tokens":0}`)
	reapZero := owner(7, record.Reap)
	reapZero.Auth, reapZero.Estimate, reapZero.Charge, reapZero.SnapshotSeq, reapZero.Digest = "d", 100, 0, 6, sum("reap d")
	rel := owner(8, record.Release)
	rel.Auth, rel.Estimate, rel.Boot = "e", 100, []byte("boot-e")
	apply(t, lWin, Applied, settle(1, "a", 40, 0), refund(2, "b"), settle(3, "s3", 12, 0), hb(4, "c", 1, 10), reapLegacy, hbZero, reapZero, rel)
	for _, w := range lWin.Request().Winners {
		switch w.AuthorizationID {
		case "a":
			saveWinner("owner_settle", w)
		case "b":
			saveWinner("owner_refund", w)
		case "c":
			saveWinner("owner_reap_legacy", w)
		case "d":
			saveWinner("owner_reap_zero_charge_legacy", w)
		case "e":
			saveWinner("owner_release", w)
		}
	}

	ld := loaded("draining")
	ld.Lease.AppliedSeq = 1
	ld.Lease.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
	ld.Holds = []store.HoldRow{
		{AuthorizationID: "rf", Estimate: 100, Deadline: deadline, Boot: boot,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("rf@1"),
			SnapshotUsage: []byte(`{"tokens":1}`), RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms")},
		{AuthorizationID: "rp", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("rp@1"),
			SnapshotUsage: []byte(`{"tokens":1}`), RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms")},
		{AuthorizationID: "rz", Estimate: 100, Deadline: deadline, Listed: true, Boot: boot},
	}
	lDrain, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	for _, row := range []store.DrainRow{
		{AuthorizationID: "st", RecordID: "d-st", Kind: "settle", Charge: 5, Estimate: 10, Digest: sum("st"),
			Money: []byte(`{"m":1}`), Cause: "past_cutoff", SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}},
		{AuthorizationID: "rf", RecordID: "d-rf", Kind: "refund", Estimate: 100, Money: []byte(`{}`), Cause: "unreachable"},
		{AuthorizationID: "rp", RecordID: "reap-rp", Kind: "reap", Charge: 10, Estimate: 100, Digest: sum("rp"),
			Money: encoded(reapMoney{Charge: 10, Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}},
		{AuthorizationID: "rz", RecordID: "reap-rz", Kind: "reap", Charge: 0, Estimate: 100, Digest: sum("rz"),
			Money: encoded(reapMoney{Charge: 0, Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true}},
	} {
		if err := lDrain.ApplyRow(row); err != nil {
			t.Fatal(err)
		}
	}
	for _, w := range lDrain.Request().Winners {
		switch w.AuthorizationID {
		case "st":
			saveWinner("drain_settle_with_snap_seq", w)
		case "rf":
			saveWinner("drain_refund_with_boot", w)
		case "rp":
			saveWinner("drain_reap_legacy", w)
		case "rz":
			saveWinner("drain_reap_zero", w)
		}
	}

	at := start.Add(5 * time.Minute)
	runReap := func(h store.HoldRow) reapFix {
		cs := &captureReapStore{}
		recs := &fakeRecords{}
		rt, err := New(Config{
			Store: cs, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 1,
			Retry: time.Millisecond, Grace: time.Minute, MaxLife: 5 * time.Minute,
			Records: recs, Wait: time.Second,
		})
		if err != nil {
			t.Fatal(err)
		}
		if !rt.reap(context.Background(), &held{id: ref.LeaseID, ref: ref, lease: &Lease{version: 3}}, h, at) {
			t.Fatal("reap returned false")
		}
		if len(recs.data) != 1 || len(cs.rows) != 1 {
			t.Fatalf("published=%d rows=%d", len(recs.data), len(cs.rows))
		}
		d := sha256.Sum256(recs.data[0])
		return reapFix{
			Body:         string(recs.data[0]),
			DigestHex:    hex.EncodeToString(d[:]),
			RowDigestHex: hex.EncodeToString(cs.rows[0].Digest),
			RowMoney:     string(cs.rows[0].Money),
			RowCharge:    cs.rows[0].Charge,
			RowOwnerSeq:  cs.rows[0].SnapshotOwnerSeq,
		}
	}
	for name, h := range map[string]store.HoldRow{
		"legacy_tokens": {
			AuthorizationID: "a1", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: sum("a1@2"),
			SnapshotUsage: []byte(`{"tokens":42}`), RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}, ReapBasis: []byte("terms"),
		},
		"legacy_out_ceil_boot": {
			AuthorizationID: "a2", Estimate: 100, Ceiling: spanner.NullInt64{Int64: 200, Valid: true}, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("a2@1"),
			SnapshotUsage: []byte(`{"out":40}`), RunningCharge: spanner.NullInt64{Int64: 150, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte(`{"model":"m"}`), Boot: boot,
		},
		"legacy_zero_charge": {
			AuthorizationID: "a3", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("a3@1"),
			SnapshotUsage: []byte(`{"tokens":0}`), RunningCharge: spanner.NullInt64{Int64: 0, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms"),
		},
		"zero_reap_with_boot": {AuthorizationID: "a4", Estimate: 100, Deadline: deadline, Listed: true, Boot: boot},
		"zero_reap_no_boot":   {AuthorizationID: "a5", Estimate: 100, Deadline: deadline, Listed: true},
	} {
		got.ReapRecords[name] = runReap(h)
	}

	for k, w := range want.Holds {
		if g := got.Holds[k]; g != w {
			t.Errorf("hold %s mismatch:\ngot:  %+v\nwant: %+v", k, g, w)
		}
	}
	for k, w := range want.Chunks {
		if g := got.Chunks[k]; g != w {
			t.Errorf("chunk %s mismatch:\ngot:  %s\nwant: %s", k, g, w)
		}
	}
	for k, w := range want.Winners {
		if g := got.Winners[k]; g != w {
			t.Errorf("winner %s mismatch:\ngot:  %+v\nwant: %+v", k, g, w)
		}
	}
	for k, w := range want.ReapRecords {
		if g := got.ReapRecords[k]; g != w {
			t.Errorf("reapRecord %s mismatch:\ngot:  %+v\nwant: %+v", k, g, w)
		}
	}

	// Control: adding the new pair alters the hold row, Work, reapRecord and digest.
	lCtrl := load(t, "open")
	hc2 := hb(1, "c", 1, 10)
	hc2.Snapshot.Counts = sampleCounts(1, 0)
	hc2.Snapshot.Endpoint = "ep-1"
	reapCtrl := owner(2, record.Reap)
	reapCtrl.Auth, reapCtrl.Estimate, reapCtrl.Charge, reapCtrl.SnapshotSeq, reapCtrl.Digest = "c", 100, 10, 1, sum("reap c")
	apply(t, lCtrl, Applied, hc2)
	if hex.EncodeToString(lCtrl.Request().PutHolds[0].SnapshotUsage) == want.Holds["hb_first_tokens"].UsageHex {
		t.Fatal("control: wrapped hold usage unexpectedly matched legacy baseline")
	}
	apply(t, lCtrl, Applied, reapCtrl)
	if string(lCtrl.Request().Winners[0].Work) == want.Winners["owner_reap_legacy"].WorkJSON {
		t.Fatal("control: wrapped owner reap Work unexpectedly matched legacy baseline")
	}
	wrappedUsage := mustEncodeUsage(t, &record.Snapshot{Usage: []byte(`{"tokens":42}`), Counts: sampleCounts(20, 22), Endpoint: "ep-1"})
	ctrlReap := runReap(store.HoldRow{
		AuthorizationID: "a1", Estimate: 100, Deadline: deadline,
		SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: sum("a1@2"),
		SnapshotUsage: wrappedUsage, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
		SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}, ReapBasis: []byte("terms"),
	})
	if ctrlReap.Body == want.ReapRecords["legacy_tokens"].Body || ctrlReap.DigestHex == want.ReapRecords["legacy_tokens"].DigestHex {
		t.Fatal("control: wrapped reapRecord unexpectedly matched legacy baseline")
	}
}

func TestApplySnapshotPrevalidationAndBatchNonPoisoning(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "testdata", "hold_usage_cases_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Version int `json:"version"`
		Cases   []struct {
			Name                  string  `json:"name"`
			RawHex                *string `json:"raw_hex"`
			AcceptLogicalNoPair   bool    `json:"accept_logical_no_pair"`
			AcceptLogicalWithPair bool    `json:"accept_logical_with_pair"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Version != 1 || len(doc.Cases) == 0 {
		t.Fatalf("unexpected fixture doc: v=%d len=%d", doc.Version, len(doc.Cases))
	}

	makeSnap := func(raw []byte, withPair bool) *record.Snapshot {
		s := &record.Snapshot{GatewaySeq: 1, Hash: sum("h"), Usage: raw, Running: 5, Deadline: deadline}
		if withPair {
			s.Counts = sampleCounts(2, 3)
			s.Endpoint = "ep-1"
		}
		return s
	}

	var acceptedHB []record.Record
	var acceptedHO []record.Record

	for _, tc := range doc.Cases {
		var raw []byte
		if tc.RawHex != nil {
			raw, err = hex.DecodeString(*tc.RawHex)
			if err != nil {
				t.Fatalf("%s: bad hex: %v", tc.Name, err)
			}
		}
		for _, withPair := range []bool{false, true} {
			wantOK := tc.AcceptLogicalNoPair
			if withPair {
				wantOK = tc.AcceptLogicalWithPair
			}
			label := fmt.Sprintf("%s/pair=%v", tc.Name, withPair)

			hbRec := owner(1, record.Heartbeat)
			hbRec.Auth, hbRec.Estimate, hbRec.First, hbRec.Basis = "a", 100, true, []byte("terms")
			hbRec.Snapshot = makeSnap(raw, withPair)

			// Valid first hold followed by tested second hold so partial traversal would mutate if buggy.
			hoRec := chunkRec(2,
				record.HeldHold{Auth: "ok", Estimate: 100, Deadline: deadline, Boot: boot,
					SnapshotSeq: 1, Basis: []byte("terms"), Snapshot: makeSnap([]byte(`{"tokens":1}`), false)},
				record.HeldHold{Auth: "test", Estimate: 100, Deadline: deadline, Boot: boot,
					SnapshotSeq: 1, Basis: []byte("terms"), Snapshot: makeSnap(raw, withPair)},
			)

			// record.Decode parity (Encode/Decode via raw JSON bytes).
			rawHB := encoded(hbRec)
			if _, decErr := record.Decode(rawHB); (decErr == nil) != wantOK {
				t.Errorf("%s: record.Decode(hb) err=%v, wantOK=%v", label, decErr, wantOK)
			} else if wantOK {
				acceptedHB = append(acceptedHB, hbRec)
			}
			rawHO := encoded(hoRec)
			if _, decErr := record.Decode(rawHO); (decErr == nil) != wantOK {
				t.Errorf("%s: record.Decode(handoff) err=%v, wantOK=%v", label, decErr, wantOK)
			} else if wantOK {
				acceptedHO = append(acceptedHO, hoRec)
			}

			// Direct Lease.Apply on clean lease.
			lHB := load(t, "open")
			beforeHB := cloneLease(lHB)
			out, applyErr := lHB.Apply(hbRec, start)
			if wantOK {
				if applyErr != nil || out != Applied {
					t.Errorf("%s: clean Apply(hb) = (%v, %v), want (Applied, nil)", label, out, applyErr)
				}
			} else {
				if applyErr == nil || lHB.Dirty() {
					t.Errorf("%s: clean Apply(hb) = (%v, %v) dirty=%v, want err and clean", label, out, applyErr, lHB.Dirty())
				}
				assertLeaseUnchanged(t, label+" clean hb", beforeHB, lHB)
			}

			ldHO := loaded("open")
			ldHO.Lease.AppliedSeq = 1
			lHO, _ := Load(ref, ldHO, 2*time.Second)
			beforeHO := cloneLease(lHO)
			out, applyErr = lHO.Apply(hoRec, start)
			if wantOK {
				if applyErr != nil || out != Applied {
					t.Errorf("%s: clean Apply(handoff) = (%v, %v), want (Applied, nil)", label, out, applyErr)
				}
			} else {
				if applyErr == nil || lHO.Dirty() {
					t.Errorf("%s: clean Apply(handoff) = (%v, %v) dirty=%v, want err and clean", label, out, applyErr, lHO.Dirty())
				}
				assertLeaseUnchanged(t, label+" clean handoff", beforeHO, lHO)
			}
		}
	}

	// Prevalidation runs before preflight on a dirty full lease (returns error, not Full)
	// and also rejects half-set pairs, invalid counts/endpoints, nil snapshot, and already-won auths.
	canonicalWrap := mustEncodeUsage(t, &record.Snapshot{Usage: []byte(`{"tokens":5}`), Counts: sampleCounts(2, 3), Endpoint: "ep-1"})
	badSnaps := map[string]*record.Snapshot{
		"nil":              nil,
		"letter_u":         {GatewaySeq: 2, Hash: sum("h"), Usage: []byte("u"), Running: 5, Deadline: deadline},
		"bare_0x01":        {GatewaySeq: 2, Hash: sum("h"), Usage: []byte{0x01}, Running: 5, Deadline: deadline},
		"unknown_ver":      {GatewaySeq: 2, Hash: sum("h"), Usage: []byte{0x01, 0x02}, Running: 5, Deadline: deadline},
		"smuggled_wrapper": {GatewaySeq: 2, Hash: sum("h"), Usage: canonicalWrap, Running: 5, Deadline: deadline},
		"counts_only":      {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: sampleCounts(2, 3)},
		"endpoint_only":    {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Endpoint: "ep-1"},
		"neg_count":        {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: &record.Counts{ReasoningTokens: -1}, Endpoint: "ep-1"},
		"blank_endpoint":   {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: sampleCounts(2, 3), Endpoint: "   "},
		"unstripped_ep":    {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: sampleCounts(2, 3), Endpoint: " ep-1"},
		"long_endpoint":    {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: sampleCounts(2, 3), Endpoint: strings.Repeat("a", 129)},
		"invalid_utf8_ep":  {GatewaySeq: 2, Hash: sum("h"), Usage: []byte(`{"tokens":5}`), Running: 5, Deadline: deadline, Counts: sampleCounts(2, 3), Endpoint: "ep\xff"},
	}
	for name, snap := range badSnaps {
		lFull := load(t, "open")
		apply(t, lFull, Applied, settle(1, "won", 10, 0))
		if err := lFull.setMaxCommitBytes(1); err != nil {
			t.Fatal(err)
		}
		before := cloneLease(lFull)
		rHB := owner(2, record.Heartbeat)
		rHB.Auth, rHB.Estimate, rHB.Snapshot = "won", 100, snap
		if out, err := lFull.Apply(rHB, start); err == nil || out == Full {
			t.Errorf("%s: full-lease Apply(hb) = (%v, %v), want error before preflight", name, out, err)
		}
		assertLeaseUnchanged(t, name+" full hb", before, lFull)

		if snap != nil {
			rHO := chunkRec(2, record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot,
				SnapshotSeq: 1, Basis: []byte("terms"), Snapshot: snap})
			if out, err := lFull.Apply(rHO, start); err == nil || out == Full {
				t.Errorf("%s: full-lease Apply(handoff) = (%v, %v), want error before preflight", name, out, err)
			}
			assertLeaseUnchanged(t, name+" full handoff", before, lFull)
		}
	}

	// Extra edge-endpoint/count records accepted by record.Decode.
	for _, ep := range []string{
		"ep-1",
		strings.Repeat("<>&", 42) + "<>",
		strings.Repeat("\U0001F600", 128),
		"a\x00b\nc\td\x7fe\x1c",
		"a" + strings.Repeat("\u2028", 126) + "a",
	} {
		for _, c := range []*record.Counts{{}, maxCountsValue()} {
			r := hb(1, "a", 1, 5)
			r.Snapshot.Counts, r.Snapshot.Endpoint = c, ep
			raw, err := record.Encode(r)
			if err != nil {
				t.Fatalf("Encode(%q): %v", ep, err)
			}
			if _, err := record.Decode(raw); err != nil {
				t.Fatalf("Decode(%q): %v", ep, err)
			}
			acceptedHB = append(acceptedHB, r)
			ho := chunkRec(2, record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot,
				SnapshotSeq: 1, Basis: []byte("terms"), Snapshot: r.Snapshot})
			rawHO, err := record.Encode(ho)
			if err != nil {
				t.Fatalf("Encode ho(%q): %v", ep, err)
			}
			if _, err := record.Decode(rawHO); err != nil {
				t.Fatalf("Decode ho(%q): %v", ep, err)
			}
			acceptedHO = append(acceptedHO, ho)
		}
	}

	// Batch non-poisoning: every accepted Heartbeat and Handoff+Manifest commits beside
	// an innocent neighbor lease in the same Store.Commit call.
	fake, s := newFakeAuditorStore(t)
	rMain := store.LeaseRef{Workspace: "ws-1", LeaseID: "lease-1"}
	rNeighbor := store.LeaseRef{Workspace: "ws-n", LeaseID: "lease-n"}
	for i, r := range acceptedHB {
		l := load(t, "open")
		apply(t, l, Applied, r)
		req := l.Request()
		addFakeLease(fake, rMain, store.Lease{Ref: rMain, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		addFakeLease(fake, rNeighbor, store.Lease{Ref: rNeighbor, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		ln, _ := Load(rNeighbor, store.Loaded{Lease: store.Lease{Ref: rNeighbor, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3}}, 2*time.Second)
		nr := hb(1, "n1", 1, 1)
		nr.Lease = rNeighbor.LeaseID
		apply(t, ln, Applied, nr)
		res, _, err := s.Commit(context.Background(), []store.CommitRequest{req, ln.Request()})
		if err != nil || len(res) != 2 || res[0].Refused != "" || res[1].Refused != "" {
			t.Fatalf("accepted hb[%d]: res=%+v err=%v", i, res, err)
		}
	}
	for i, r := range acceptedHO {
		ld := loaded("open")
		ld.Lease.AppliedSeq = 1
		l, _ := Load(ref, ld, 2*time.Second)
		_ = l.LoadWinners(ld.Lease, nil)
		apply(t, l, Applied, r, manifestRec(3, digestOf(t, r.Holds...), 2))
		req := l.Request()
		addFakeLease(fake, rMain, store.Lease{Ref: rMain, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		addFakeLease(fake, rNeighbor, store.Lease{Ref: rNeighbor, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		ln, _ := Load(rNeighbor, store.Loaded{Lease: store.Lease{Ref: rNeighbor, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 3}}, 2*time.Second)
		nr := hb(1, "n1", 1, 1)
		nr.Lease = rNeighbor.LeaseID
		apply(t, ln, Applied, nr)
		res, _, err := s.Commit(context.Background(), []store.CommitRequest{req, ln.Request()})
		if err != nil || len(res) != 2 || res[0].Refused != "" || res[1].Refused != "" {
			t.Fatalf("accepted ho[%d]: res=%+v err=%v", i, res, err)
		}
	}

	// Control: an unvalidated HoldRow carrying "u" directly IS rejected with store.LocalError.
	badReq := store.CommitRequest{
		Ref: rMain, ReadVersion: 3, AppliedSeq: 1,
		PutHolds: []store.HoldRow{{
			AuthorizationID: "a", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("h"),
			SnapshotUsage: []byte("u"), RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
		}},
	}
	_, _, err = s.Commit(context.Background(), []store.CommitRequest{badReq})
	var local store.LocalError
	if !errors.As(err, &local) {
		t.Fatalf("control: expected store.LocalError for invalid HoldRow.SnapshotUsage, got %v", err)
	}
}

func TestHeartbeatReplaceClearManifestMergeAndReapUnwrap(t *testing.T) {
	// R1 -> R2 wraps without HTML escaping, R2 -> R2 replaces, R2 -> R1 clears to plain {"tokens":N}.
	l := load(t, "open")
	apply(t, l, Applied, hb(1, "a", 1, 10))
	assertIncrementalExact(t, l, "r1")
	if string(l.Request().PutHolds[0].SnapshotUsage) != `{"tokens":1}` {
		t.Fatalf("r1 usage = %q", l.Request().PutHolds[0].SnapshotUsage)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "open"}); err != nil {
		t.Fatal(err)
	}

	r2 := hb(2, "a", 2, 20)
	r2.Snapshot.Usage = []byte(`{"tokens":25}`)
	r2.Snapshot.Counts = sampleCounts(10, 15)
	r2.Snapshot.Endpoint = "ep<a&b>"
	apply(t, l, Applied, r2)
	assertIncrementalExact(t, l, "r2")
	gotWrap := l.Request().PutHolds[0].SnapshotUsage
	if !bytes.HasPrefix(gotWrap, []byte{record.HoldUsageMagic, record.HoldUsageVersion}) || bytes.Contains(gotWrap, []byte(`\u003c`)) {
		t.Fatalf("r2 usage not no-escape wrapper: %q", gotWrap)
	}
	u, c, ep, err := record.DecodeHoldUsage(gotWrap)
	if err != nil || string(u) != `{"tokens":25}` || !reflect.DeepEqual(c, r2.Snapshot.Counts) || ep != "ep<a&b>" {
		t.Fatalf("DecodeHoldUsage(r2) = (%q, %+v, %q, %v)", u, c, ep, err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 5, State: "open"}); err != nil {
		t.Fatal(err)
	}

	r2b := hb(3, "a", 3, 30)
	r2b.Snapshot.Usage = []byte(`{"tokens":7}`)
	r2b.Snapshot.Counts = &record.Counts{InputTokens: 3, OutputTokens: 4}
	r2b.Snapshot.Endpoint = "ep-two"
	apply(t, l, Applied, r2b)
	assertIncrementalExact(t, l, "r2b")
	u, c, ep, err = record.DecodeHoldUsage(l.Request().PutHolds[0].SnapshotUsage)
	if err != nil || string(u) != `{"tokens":7}` || !reflect.DeepEqual(c, r2b.Snapshot.Counts) || ep != "ep-two" {
		t.Fatalf("DecodeHoldUsage(r2b) = (%q, %+v, %q, %v)", u, c, ep, err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 6, State: "open"}); err != nil {
		t.Fatal(err)
	}

	r1Clear := hb(4, "a", 4, 40)
	r1Clear.Snapshot.Usage = []byte(`{"tokens":99}`)
	apply(t, l, Applied, r1Clear)
	assertIncrementalExact(t, l, "r2->r1 clear")
	req := l.Request()
	if len(req.PutHolds) != 1 || string(req.PutHolds[0].SnapshotUsage) != `{"tokens":99}` {
		t.Fatalf("r2->r1 clear did not revert hold: %+v", req.PutHolds)
	}

	// Preflight for wrapped Heartbeat uses encoded wrapper length, not raw {"tokens":1}.
	setupWrappedHB := func() (*Lease, record.Record) {
		lw := load(t, "open")
		apply(t, lw, Applied, refund(1, "seed"))
		rh := hb(2, "w", 1, 5)
		rh.Snapshot.Counts = sampleCounts(2, 3)
		rh.Snapshot.Endpoint = strings.Repeat("x", 128)
		return lw, rh
	}
	probe, rh := setupWrappedHB()
	cost, err := probe.recordCost(rh)
	if err != nil {
		t.Fatal(err)
	}
	unwrapped := store.HoldWriteBytes(ref, "w", len(rh.Snapshot.Hash), len(rh.Snapshot.Usage), len(rh.Basis), 0)
	if cost.bytes <= unwrapped {
		t.Fatalf("wrapped hb cost %d did not exceed unwrapped %d", cost.bytes, unwrapped)
	}
	exact := probe.commitBytes() + cost.bytes
	lwFull, rhFull := setupWrappedHB()
	_ = lwFull.setMaxCommitBytes(exact - 1)
	snapFull := cloneLease(lwFull)
	if out, err := lwFull.Apply(rhFull, start); err != nil || out != Full {
		t.Fatalf("wrapped hb bytes-1 = (%v, %v), want (Full, nil)", out, err)
	}
	assertLeaseUnchanged(t, "wrapped hb bytes-1", snapFull, lwFull)
	_ = lwFull.setMaxCommitBytes(exact)
	if out, err := lwFull.Apply(rhFull, start); err != nil || out != Applied {
		t.Fatalf("wrapped hb bytes exact = (%v, %v), want (Applied, nil)", out, err)
	}
	if lwFull.commitBytes() > exact {
		t.Fatalf("wrapped hb commitBytes %d > exact %d", lwFull.commitBytes(), exact)
	}
	assertIncrementalExact(t, lwFull, "wrapped hb exact")

	// Manifest merge takes the higher SnapshotOwnerSeq whole (and chunk on tie), never mixing.
	snapW := &record.Snapshot{GatewaySeq: 2, Hash: sum("w"), Usage: []byte(`{"tokens":11}`), Running: 10, Deadline: deadline,
		Counts: sampleCounts(5, 6), Endpoint: "ep-w"}
	wrapW := mustEncodeUsage(t, snapW)
	snapL := &record.Snapshot{GatewaySeq: 2, Hash: sum("l"), Usage: []byte(`{"tokens":22}`), Running: 12, Deadline: deadline}
	legacyL := []byte(`{"tokens":22}`)
	mergeCases := []struct {
		name      string
		curSeq    int64
		curUsage  []byte
		curHash   []byte
		curRun    int64
		curBasis  []byte
		curBoot   []byte
		chunkSeq  int64
		chunkSnap *record.Snapshot
		chunkBoot []byte
		wantUsage []byte
		wantHash  []byte
		wantRun   int64
		wantSeq   int64
		wantBoot  []byte
	}{
		{"existing_wrapped_higher", 3, wrapW, sum("w"), 10, []byte("terms"), nil, 2, snapL, boot, wrapW, sum("w"), 10, 3, boot},
		{"existing_undecodable_higher", 3, []byte{0x01, 0x02}, sum("w"), 10, []byte("terms"), boot, 2, snapL, boot, nil, sum("w"), 10, 3, boot},
		{"existing_legacy_higher", 3, legacyL, sum("l"), 12, []byte("terms"), boot, 2, snapW, []byte("b2"), legacyL, sum("l"), 12, 3, boot},
		{"chunk_wrapped_higher", 2, legacyL, sum("l"), 12, []byte("terms"), boot, 3, snapW, nil, wrapW, sum("w"), 10, 3, boot},
		{"chunk_legacy_higher", 2, wrapW, sum("w"), 10, []byte("terms"), boot, 3, snapL, nil, legacyL, sum("l"), 12, 3, boot},
		{"existing_wrapped_vs_nil_chunk", 2, wrapW, sum("w"), 10, []byte("terms"), nil, 0, nil, boot, wrapW, sum("w"), 10, 2, boot},
		{"tie_chunk_wrapped_wins", 2, legacyL, sum("l"), 12, []byte("terms"), nil, 2, snapW, boot, wrapW, sum("w"), 10, 2, boot},
		{"tie_chunk_legacy_wins", 2, wrapW, sum("w"), 10, []byte("terms"), nil, 2, snapL, boot, legacyL, sum("l"), 12, 2, boot},
	}
	for _, mc := range mergeCases {
		ld := loaded("open")
		ld.Lease.AppliedSeq = 3
		ld.Holds = []store.HoldRow{{
			AuthorizationID: "a", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, SnapshotHash: mc.curHash,
			SnapshotUsage: mc.curUsage, RunningCharge: spanner.NullInt64{Int64: mc.curRun, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: mc.curSeq, Valid: true},
			ReapBasis:        mc.curBasis, Boot: mc.curBoot,
		}}
		lm, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		_ = lm.LoadWinners(ld.Lease, nil)
		hhBoot := mc.chunkBoot
		if hhBoot == nil {
			hhBoot = []byte("cb")
		}
		hh := record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: hhBoot}
		if mc.chunkSnap != nil {
			hh.Snapshot, hh.SnapshotSeq, hh.Basis = mc.chunkSnap, mc.chunkSeq, []byte("chunk terms")
		}
		apply(t, lm, Applied, chunkRec(4, hh), manifestRec(5, digestOf(t, hh), 4))
		assertIncrementalExact(t, lm, mc.name)
		gotRow := lm.holds["a"].row
		if !gotRow.Listed || !bytesEqualNil(gotRow.SnapshotUsage, mc.wantUsage) || !bytes.Equal(gotRow.SnapshotHash, mc.wantHash) ||
			gotRow.RunningCharge.Int64 != mc.wantRun || gotRow.SnapshotOwnerSeq.Int64 != mc.wantSeq {
			t.Errorf("%s: got row %+v", mc.name, gotRow)
		}
		wantBasis := "terms"
		if mc.chunkSnap != nil && mc.chunkSeq >= mc.curSeq {
			wantBasis = "chunk terms"
		}
		if string(gotRow.ReapBasis) != wantBasis {
			t.Errorf("%s: basis = %q, want %q", mc.name, gotRow.ReapBasis, wantBasis)
		}
		if mc.chunkBoot != nil && !bytes.Equal(gotRow.Boot, mc.wantBoot) {
			t.Errorf("%s: boot = %q, want %q", mc.name, gotRow.Boot, mc.wantBoot)
		}
	}

	// A stored chunk with an invalid snapshot lists no hold.
	for _, tc := range []struct {
		name     string
		endpoint string
		want     int
	}{{"paired", "ep", 2}, {"counts without an endpoint", "", 0}} {
		good := record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot}
		second := good
		second.Auth, second.SnapshotSeq, second.Basis = "b", 1, []byte("terms")
		second.Snapshot = &record.Snapshot{GatewaySeq: 1, Hash: sum("b"), Usage: []byte(`{"tokens":11}`), Deadline: deadline,
			Counts: sampleCounts(5, 6), Endpoint: "ep"}
		digest := digestOf(t, good, second)
		second.Snapshot.Endpoint = tc.endpoint
		ld := loaded("open")
		ld.Lease.AppliedSeq, ld.Chunks = 2, []store.Chunk{{Seq: 2, Holds: encoded([]record.HeldHold{good, second})}}
		lc, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		_ = lc.LoadWinners(ld.Lease, nil)
		apply(t, lc, Applied, manifestRec(3, digest, 2))
		if len(lc.holds) != tc.want || len(lc.Request().PutHolds) != tc.want {
			t.Errorf("%s: kept %d holds and writes %d, want %d", tc.name, len(lc.holds), len(lc.Request().PutHolds), tc.want)
		}
	}

	// Manifest preflight uses MaxWrappedUsageBytes for wrapped held snapshots.
	setupMan := func() (*Lease, record.Record) {
		ld := loaded("open")
		ld.Lease.AppliedSeq = 1
		lm, _ := Load(ref, ld, 2*time.Second)
		_ = lm.LoadWinners(ld.Lease, nil)
		hh := record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot,
			SnapshotSeq: 1, Basis: []byte("terms"), Snapshot: snapW}
		apply(t, lm, Applied, chunkRec(2, hh))
		return lm, manifestRec(3, digestOf(t, hh), 2)
	}
	pm, rm := setupMan()
	mc, err := pm.recordCost(rm)
	if err != nil {
		t.Fatal(err)
	}
	wantManBytes := store.HoldWriteBytes(ref, "a", len(snapW.Hash), record.MaxWrappedUsageBytes, len("terms"), len(boot))
	if mc.bytes != wantManBytes {
		t.Fatalf("manifest wrapped cost = %d, want %d", mc.bytes, wantManBytes)
	}
	mExact := pm.commitBytes() + mc.bytes
	lm2, rm2 := setupMan()
	_ = lm2.setMaxCommitBytes(mExact - 1)
	if out, err := lm2.Apply(rm2, start); err != nil || out != Full {
		t.Fatalf("manifest wrapped bytes-1 = (%v, %v), want (Full, nil)", out, err)
	}
	_ = lm2.setMaxCommitBytes(mExact)
	if out, err := lm2.Apply(rm2, start); err != nil || out != Applied {
		t.Fatalf("manifest wrapped exact = (%v, %v), want (Applied, nil)", out, err)
	}
	if lm2.commitBytes() > mExact {
		t.Fatalf("manifest wrapped commitBytes %d > exact %d", lm2.commitBytes(), mExact)
	}
	assertIncrementalExact(t, lm2, "manifest wrapped exact")

	// Owner reap and drain reap unwrap (including zero-cost all-zero counts, mismatch, missing hold, settle, corrupt bytes).
	lo := load(t, "open")
	hbFull := hb(1, "full", 1, 15)
	hbFull.Snapshot.Counts, hbFull.Snapshot.Endpoint = sampleCounts(5, 10), "ep<1>"
	hbZero := hb(2, "zero", 1, 0)
	hbZero.Snapshot.Usage = []byte(`{"tokens":0}`)
	hbZero.Snapshot.Counts, hbZero.Snapshot.Endpoint = &record.Counts{}, "ep-zero"
	hbMis1 := hb(3, "mis", 1, 5)
	hbMis2 := hb(4, "mis", 2, 9)
	hbMis2.Snapshot.Counts, hbMis2.Snapshot.Endpoint = sampleCounts(4, 5), "ep-mis"
	hbSet := hb(5, "set", 1, 10)
	hbSet.Snapshot.Counts, hbSet.Snapshot.Endpoint = sampleCounts(5, 5), "ep-set"

	mkOwnerReap := func(seq int64, auth string, charge, snapSeq int64) record.Record {
		r := owner(seq, record.Reap)
		r.Auth, r.Estimate, r.Charge, r.SnapshotSeq, r.Digest = auth, 100, charge, snapSeq, sum("rp "+auth)
		return r
	}
	apply(t, lo, Applied, hbFull, hbZero, hbMis1, hbMis2, hbSet,
		mkOwnerReap(6, "full", 15, 1),
		mkOwnerReap(7, "zero", 0, 2),
		mkOwnerReap(8, "mis", 5, 3),
		mkOwnerReap(9, "none", 5, 1),
		settle(10, "set", 10, 0),
	)
	assertIncrementalExact(t, lo, "owner reaps")
	byAuth := map[string]store.Winner{}
	for _, w := range lo.Request().Winners {
		byAuth[w.AuthorizationID] = w
	}
	var wf, wz, wm, wn, ws Work
	_ = json.Unmarshal(byAuth["full"].Work, &wf)
	_ = json.Unmarshal(byAuth["zero"].Work, &wz)
	_ = json.Unmarshal(byAuth["mis"].Work, &wm)
	_ = json.Unmarshal(byAuth["none"].Work, &wn)
	_ = json.Unmarshal(byAuth["set"].Work, &ws)
	if !reflect.DeepEqual(wf.Counts, hbFull.Snapshot.Counts) || wf.Endpoint != "ep<1>" || wf.V != 1 || wf.SnapshotSeq != 1 {
		t.Fatalf("owner reap full work = %+v", wf)
	}
	if wz.Counts == nil || *wz.Counts != (record.Counts{}) || wz.Endpoint != "ep-zero" || wz.SnapshotSeq != 2 {
		t.Fatalf("owner reap zero-cost work = %+v", wz)
	}
	for _, k := range []string{"cache_creation_input_tokens", "cache_read_input_tokens", "input_tokens",
		"output_tokens", "price_tier_input_tokens", "reasoning_tokens"} {
		if !bytes.Contains(byAuth["zero"].Work, []byte(`"`+k+`":0`)) {
			t.Errorf("owner reap zero-cost work missing %s:0 in %s", k, byAuth["zero"].Work)
		}
	}
	if wm.Counts != nil || wm.Endpoint != "" || wn.Counts != nil || wn.Endpoint != "" || ws.Counts != nil || ws.Endpoint != "" {
		t.Fatalf("unexpected counts/endpoint on mis=%+v none=%+v set=%+v", wm, wn, ws)
	}

	// Owner reap preflight includes attached Counts and Endpoint bytes.
	setupOR := func() (*Lease, record.Record) {
		lx := load(t, "open")
		rx := hb(1, "x", 1, 10)
		rx.Snapshot.Counts, rx.Snapshot.Endpoint = sampleCounts(1, 2), strings.Repeat("e", 128)
		apply(t, lx, Applied, rx)
		return lx, mkOwnerReap(2, "x", 10, 1)
	}
	po, ro := setupOR()
	oc, err := po.recordCost(ro)
	if err != nil {
		t.Fatal(err)
	}
	oExact := po.commitBytes() + oc.bytes
	lo2, ro2 := setupOR()
	_ = lo2.setMaxCommitBytes(oExact - 1)
	if out, err := lo2.Apply(ro2, start); err != nil || out != Full {
		t.Fatalf("owner reap bytes-1 = (%v, %v), want (Full, nil)", out, err)
	}
	_ = lo2.setMaxCommitBytes(oExact)
	if out, err := lo2.Apply(ro2, start); err != nil || out != Applied {
		t.Fatalf("owner reap exact = (%v, %v), want (Applied, nil)", out, err)
	}
	assertIncrementalExact(t, lo2, "owner reap exact")

	// Drain reap unwrap + corrupt snapshot_usage fail-closed (both owner and drain).
	corruptBytes := map[string][]byte{
		"bare_0x01":   {0x01},
		"ver_0x02":    {0x01, 0x02, 0xde, 0xad},
		"bad_json":    []byte("\x01\x01{"),
		"non_canon":   append([]byte{0x01, 0x01}, []byte(`{"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":0,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},"endpoint":"\u003c","tokens":0}`)...),
		"letter_u":    []byte("u"),
		"empty_slice": {},
	}
	zeroWrap := mustEncodeUsage(t, &record.Snapshot{Usage: []byte(`{"tokens":0}`), Counts: &record.Counts{}, Endpoint: "ep-z"})
	ld := loaded("draining")
	ld.Lease.AppliedSeq = 5
	ld.Lease.BoundarySeq = spanner.NullInt64{Int64: 5, Valid: true}
	ld.Holds = []store.HoldRow{
		{AuthorizationID: "df", Estimate: 100, Deadline: deadline, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true},
			SnapshotHash: sum("w"), SnapshotUsage: wrapW, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}, ReapBasis: []byte("terms")},
		{AuthorizationID: "dzc", Estimate: 100, Deadline: deadline, SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true},
			SnapshotHash: sum("z"), SnapshotUsage: zeroWrap, RunningCharge: spanner.NullInt64{Int64: 0, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}, ReapBasis: []byte("terms")},
		{AuthorizationID: "ds", Estimate: 100, Deadline: deadline, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true},
			SnapshotHash: sum("w"), SnapshotUsage: wrapW, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}, ReapBasis: []byte("terms")},
		{AuthorizationID: "dm", Estimate: 100, Deadline: deadline, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true},
			SnapshotHash: sum("w"), SnapshotUsage: wrapW, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 4, Valid: true}, ReapBasis: []byte("terms")},
	}
	for name, raw := range corruptBytes {
		ld.Holds = append(ld.Holds, store.HoldRow{
			AuthorizationID: "dc-" + name, Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum(name),
			SnapshotUsage: raw, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}, ReapBasis: []byte("terms"),
		})
	}
	lDr, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	rows := []store.DrainRow{
		{AuthorizationID: "df", RecordID: "reap-df", Kind: "reap", Charge: 10, Estimate: 100, Digest: sum("df"),
			Money: encoded(reapMoney{Charge: 10, Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}},
		{AuthorizationID: "dzc", RecordID: "reap-dzc", Kind: "reap", Charge: 0, Estimate: 100, Digest: sum("dzc"),
			Money: encoded(reapMoney{Charge: 0, Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}},
		{AuthorizationID: "dm", RecordID: "reap-dm", Kind: "reap", Charge: 10, Estimate: 100, Digest: sum("dm"),
			Money: encoded(reapMoney{Charge: 10, Estimate: 100}), Cause: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true}},
		{AuthorizationID: "ds", RecordID: "d-ds", Kind: "settle", Charge: 10, Estimate: 100, Digest: sum("ds"),
			Money: []byte(`{}`), Cause: "past_cutoff", SnapshotOwnerSeq: spanner.NullInt64{Int64: 3, Valid: true}},
	}
	for name := range corruptBytes {
		rows = append(rows, store.DrainRow{
			AuthorizationID: "dc-" + name, RecordID: "reap-dc-" + name, Kind: "reap", Charge: 5, Estimate: 100,
			Digest: sum("dc-" + name), Money: encoded(reapMoney{Charge: 5, Estimate: 100}), Cause: "reap",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 2, Valid: true},
		})
	}
	for _, row := range rows {
		if err := lDr.ApplyRow(row); err != nil {
			t.Fatalf("ApplyRow(%s): %v", row.AuthorizationID, err)
		}
	}
	dByAuth := map[string]Work{}
	for _, w := range lDr.Request().Winners {
		var wk Work
		if err := json.Unmarshal(w.Work, &wk); err != nil {
			t.Fatal(err)
		}
		dByAuth[w.AuthorizationID] = wk
	}
	if !reflect.DeepEqual(dByAuth["df"].Counts, snapW.Counts) || dByAuth["df"].Endpoint != "ep-w" || dByAuth["df"].SnapshotSeq != 2 {
		t.Fatalf("drain reap df = %+v", dByAuth["df"])
	}
	if dByAuth["dzc"].Counts == nil || *dByAuth["dzc"].Counts != (record.Counts{}) || dByAuth["dzc"].Endpoint != "ep-z" || dByAuth["dzc"].SnapshotSeq != 3 {
		t.Fatalf("drain reap dzc = %+v", dByAuth["dzc"])
	}
	if dByAuth["dm"].Counts != nil || dByAuth["dm"].Endpoint != "" || dByAuth["ds"].Counts != nil || dByAuth["ds"].Endpoint != "" || dByAuth["ds"].SnapshotSeq != 3 {
		t.Fatalf("drain dm=%+v ds=%+v", dByAuth["dm"], dByAuth["ds"])
	}
	for name := range corruptBytes {
		wk := dByAuth["dc-"+name]
		if wk.Counts != nil || wk.Endpoint != "" || wk.SnapshotSeq != 2 {
			t.Errorf("drain corrupt %s did not fail closed: %+v", name, wk)
		}
	}

	// Owner reap fail-closed on corrupt SnapshotUsage loaded directly.
	for name, raw := range corruptBytes {
		ldo := loaded("open")
		ldo.Lease.AppliedSeq = 1
		ldo.Holds = []store.HoldRow{{
			AuthorizationID: "a", Estimate: 100, Deadline: deadline,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum(name),
			SnapshotUsage: raw, RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms"),
		}}
		lx, err := Load(ref, ldo, 2*time.Second)
		if err != nil {
			t.Fatalf("Load corrupt %s: %v", name, err)
		}
		apply(t, lx, Applied, mkOwnerReap(2, "a", 5, 1))
		var wk Work
		if err := json.Unmarshal(lx.Request().Winners[0].Work, &wk); err != nil {
			t.Fatal(err)
		}
		if wk.Counts != nil || wk.Endpoint != "" || wk.SnapshotSeq != 1 {
			t.Errorf("owner corrupt %s did not fail closed: %+v", name, wk)
		}
	}
}

func TestApplyRowReapGuards(t *testing.T) {
	newDraining := func(holds []store.HoldRow, winners ...store.Winner) *Lease {
		ld := loaded("draining")
		ld.Lease.AppliedSeq = 2
		ld.Lease.BoundarySeq = spanner.NullInt64{Int64: 2, Valid: true}
		ld.Holds = holds
		if len(winners) > 0 {
			ld.Packs = []store.Pack{{CommitVersion: 1, Winners: winners}}
		}
		l, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		return l
	}
	baseRow := func(auth string) store.DrainRow {
		return store.DrainRow{
			AuthorizationID: auth, RecordID: "reap-" + auth, Kind: "reap", Charge: 0, Estimate: 100,
			Digest: sum("rp"), Money: encoded(reapMoney{Charge: 0, Estimate: 100}), Cause: "reap",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true},
		}
	}

	// Positive control: valid zero reap with and without Boot.
	for _, b := range [][]byte{nil, boot} {
		l := newDraining([]store.HoldRow{{AuthorizationID: "z", Estimate: 100, Deadline: deadline, Listed: true, Boot: b}})
		if err := l.ApplyRow(baseRow("z")); err != nil {
			t.Fatalf("valid zero reap (boot=%q): %v", b, err)
		}
		if _, ok := l.holds["z"]; ok || len(l.Request().Winners) != 1 {
			t.Fatalf("valid zero reap did not record winner/delete hold")
		}
		var m map[string]any
		_ = json.Unmarshal(l.Request().Winners[0].Work, &m)
		for _, k := range []string{"snap", "counts", "endpoint"} {
			if _, has := m[k]; has {
				t.Errorf("zero reap Work unexpectedly carries %q: %s", k, l.Request().Winners[0].Work)
			}
		}
	}

	// Already-won skip stays first, even when hold is absent and row would fail the reap guard.
	lw := newDraining(nil, store.Winner{AuthorizationID: "won", Kind: "reap", RecordID: "reap-won"})
	for _, r := range []store.DrainRow{
		{AuthorizationID: "won", RecordID: "r1", Kind: "reap"},
		{AuthorizationID: "won", RecordID: "r2", Kind: "reap", SnapshotOwnerSeq: spanner.NullInt64{Int64: -1, Valid: true}},
		{AuthorizationID: "won", RecordID: "r3", Kind: "reap", Charge: 5, DoorRaise: 2, SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true}},
	} {
		before := cloneLease(lw)
		if err := lw.ApplyRow(r); err != nil {
			t.Errorf("already-won %s returned err=%v, want nil", r.RecordID, err)
		}
		assertLeaseUnchanged(t, "already-won "+r.RecordID, before, lw)
	}

	// Negative cases: rejected with non-ErrPackFull, non-ErrWinnerTooLarge error and zero mutation.
	cleanListed := store.HoldRow{AuthorizationID: "a", Estimate: 100, Deadline: deadline, Listed: true}
	withHold := func(fn func(*store.HoldRow)) []store.HoldRow {
		h := cleanListed
		fn(&h)
		return []store.HoldRow{h}
	}
	withRow := func(fn func(*store.DrainRow)) store.DrainRow {
		r := baseRow("a")
		fn(&r)
		return r
	}
	negCases := []struct {
		name  string
		holds []store.HoldRow
		row   store.DrainRow
	}{
		{"null_seq", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.SnapshotOwnerSeq = spanner.NullInt64{} })},
		{"neg_seq", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.SnapshotOwnerSeq = spanner.NullInt64{Int64: -1, Valid: true} })},
		{"missing_hold", nil, baseRow("a")},
		{"unlisted_hold", withHold(func(h *store.HoldRow) { h.Listed = false }), baseRow("a")},
		{"pos_charge", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.Charge = 1 })},
		{"neg_charge", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.Charge = -1 })},
		{"pos_door_raise", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.DoorRaise = 1 })},
		{"neg_door_raise", []store.HoldRow{cleanListed}, withRow(func(r *store.DrainRow) { r.DoorRaise = -1 })},
		{"ev_owner_seq", withHold(func(h *store.HoldRow) { h.SnapshotOwnerSeq = spanner.NullInt64{Int64: 1, Valid: true} }), baseRow("a")},
		{"ev_snap_seq", withHold(func(h *store.HoldRow) { h.SnapshotSeq = spanner.NullInt64{Int64: 1, Valid: true} }), baseRow("a")},
		{"ev_running_zero", withHold(func(h *store.HoldRow) { h.RunningCharge = spanner.NullInt64{Int64: 0, Valid: true} }), baseRow("a")},
		{"ev_hash", withHold(func(h *store.HoldRow) { h.SnapshotHash = sum("h") }), baseRow("a")},
		{"ev_hash_empty_non_nil", withHold(func(h *store.HoldRow) { h.SnapshotHash = []byte{} }), baseRow("a")},
		{"ev_usage", withHold(func(h *store.HoldRow) { h.SnapshotUsage = []byte("{}") }), baseRow("a")},
		{"ev_usage_empty_non_nil", withHold(func(h *store.HoldRow) { h.SnapshotUsage = []byte{} }), baseRow("a")},
		{"ev_basis", withHold(func(h *store.HoldRow) { h.ReapBasis = []byte("b") }), baseRow("a")},
		{"ev_basis_empty_non_nil", withHold(func(h *store.HoldRow) { h.ReapBasis = []byte{} }), baseRow("a")},
	}
	for _, tc := range negCases {
		l := newDraining(tc.holds)
		before := cloneLease(l)
		err := l.ApplyRow(tc.row)
		if err == nil || errors.Is(err, ErrPackFull) || errors.Is(err, ErrWinnerTooLarge) {
			t.Errorf("%s: ApplyRow err=%v, want non-budget error", tc.name, err)
		}
		assertLeaseUnchanged(t, tc.name, before, l)
	}

	// The guard runs before each size limit. The same row passes the guard
	// with a listed hold, and the limit refuses it.
	for _, tc := range []struct {
		limit func(*Lease) error
		want  error
	}{
		{func(l *Lease) error { return l.setMaxCommitBytes(1) }, ErrPackFull},
		{func(l *Lease) error { return errors.Join(l.setMaxPackBytes(10), l.setMaxPackCellBytes(10)) }, ErrWinnerTooLarge},
	} {
		for _, listed := range []bool{true, false} {
			l := newDraining(withHold(func(h *store.HoldRow) { h.Listed = listed }))
			seed := store.DrainRow{AuthorizationID: "seed", RecordID: "s1", Kind: "refund", Money: []byte(`{}`), Cause: "c"}
			if err := errors.Join(l.ApplyRow(seed), tc.limit(l)); err != nil {
				t.Fatal(err)
			}
			before := cloneLease(l)
			err := l.ApplyRow(baseRow("a"))
			if errors.Is(err, tc.want) != listed || err == nil || !listed && (errors.Is(err, ErrPackFull) || errors.Is(err, ErrWinnerTooLarge)) {
				t.Errorf("limit %v, listed %v: ApplyRow err = %v", tc.want, listed, err)
			}
			assertLeaseUnchanged(t, "guard precedence", before, l)
		}
	}
}

// Only a reap's work has a snapshot's counts. A settle states no snapshot, which
// is not the same as a stored sequence of 0.
func TestASettleTakesNoCountsFromItsHold(t *testing.T) {
	wrapped := mustEncodeUsage(t, &record.Snapshot{GatewaySeq: 2, Hash: sum("w"), Usage: []byte(`{"tokens":11}`), Running: 10,
		Deadline: deadline, Counts: sampleCounts(5, 6), Endpoint: "ep"})
	for _, ownerSeq := range []int64{0, 5} {
		ld := loaded("open")
		ld.Lease.AppliedSeq = 9
		ld.Holds = []store.HoldRow{{AuthorizationID: "a", Estimate: 100, Deadline: deadline, SnapshotUsage: wrapped,
			SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: ownerSeq, Valid: true}}}
		l, err := Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		apply(t, l, Applied, settle(10, "a", 7, 0))
		if won := l.Request().Winners; len(won) != 1 || bytes.Contains(won[0].Work, []byte("counts")) {
			t.Errorf("owner seq %d: winners = %+v", ownerSeq, won)
		}
	}
}

// Whatever snapshot columns a hold's stored row has, no record applied over it
// makes a request that a commit refuses, loses a stored charge, or lists the
// hold for a reap at zero.
func TestNoStoredHoldStopsItsLeaseCommits(t *testing.T) {
	_, client := storetest.StartFakeSpanner(t)
	s, err := store.New(client, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000, RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	// Commit checks its requests before it looks at its context.
	done, cancel := context.WithCancel(t.Context())
	cancel()
	wrapped := mustEncodeUsage(t, &record.Snapshot{GatewaySeq: 2, Hash: sum("w"), Usage: []byte(`{"tokens":11}`), Running: 10,
		Deadline: deadline, Counts: sampleCounts(5, 6), Endpoint: "ep"})
	null := spanner.NullInt64{}
	num := func(n int64) spanner.NullInt64 { return spanner.NullInt64{Int64: n, Valid: true} }
	heldAt := func(seq int64) record.HeldHold {
		h := record.HeldHold{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot}
		if seq > 0 {
			h.Snapshot, h.SnapshotSeq, h.Basis = hb(seq, "a", 1, 3).Snapshot, seq, []byte("chunk terms")
		}
		return h
	}
	other := record.HeldHold{Auth: "b", Estimate: 100, Deadline: deadline, Boot: boot}
	manifest := func(h record.HeldHold) []record.Record {
		return []record.Record{chunkRec(10, h, other), manifestRec(11, digestOf(t, h, other), 10)}
	}
	applied := map[string][]record.Record{
		"heartbeat": {hb(10, "a", 3, 12)}, "no snapshot": manifest(heldAt(0)),
		"older snapshot": manifest(heldAt(4)), "newer snapshot": manifest(heldAt(6)),
	}
	tried := 0
	for _, owner := range []spanner.NullInt64{null, num(0), num(5)} {
		for _, gseq := range []spanner.NullInt64{null, num(2)} {
			for _, running := range []spanner.NullInt64{null, num(10)} {
				for _, hash := range [][]byte{nil, {}, sum("w")} {
					for _, usage := range [][]byte{nil, {}, {0x01, 0x02}, []byte(`{"tokens":7}`), wrapped} {
						for _, basis := range [][]byte{nil, {}, []byte("terms")} {
							stored := store.HoldRow{AuthorizationID: "a", Estimate: 100, Deadline: deadline, SnapshotSeq: gseq,
								RunningCharge: running, SnapshotOwnerSeq: owner, SnapshotHash: hash, SnapshotUsage: usage, ReapBasis: basis}
							bare := !owner.Valid && !gseq.Valid && !running.Valid && hash == nil && usage == nil && basis == nil
							whole := owner.Int64 == 5 && gseq.Valid && running.Valid
							for name, recs := range applied {
								tried++
								ld := loaded("open")
								ld.Lease.AppliedSeq, ld.Holds = 9, []store.HoldRow{stored}
								l, err := Load(ref, ld, 2*time.Second)
								if err != nil {
									t.Fatal(err)
								}
								if err := l.LoadWinners(ld.Lease, nil); err != nil {
									t.Fatal(err)
								}
								apply(t, l, Applied, recs...)
								assertIncrementalExact(t, l, name)
								if _, _, err := s.Commit(done, []store.CommitRequest{l.Request()}); spanner.ErrCode(err) != codes.Canceled {
									t.Fatalf("%s over %+v: commit refused: %v", name, stored, err)
								}
								got := l.holds["a"].row
								switch {
								case name == "heartbeat":
									if got.RunningCharge != num(12) || got.SnapshotOwnerSeq != num(10) {
										t.Fatalf("heartbeat over %+v: %+v", stored, got)
									}
									continue
								case !bare && !whole:
									if !holdRowEqual(got, stored) {
										t.Fatalf("%s changed part of a snapshot %+v to %+v", name, stored, got)
									}
								case whole && name != "newer snapshot":
									if !got.Listed || got.RunningCharge != running || got.SnapshotOwnerSeq != owner || got.SnapshotSeq != gseq {
										t.Fatalf("%s over %+v lost the newer snapshot: %+v", name, stored, got)
									}
								default:
									if !got.Listed || got.SnapshotOwnerSeq.Valid != (name != "no snapshot") {
										t.Fatalf("%s over %+v: %+v", name, stored, got)
									}
								}
								if b := l.holds["b"]; b == nil || !b.row.Listed {
									t.Fatalf("%s over %+v: the other hold is not listed", name, stored)
								}
							}
						}
					}
				}
			}
		}
	}
	if tried != 3*2*2*3*5*3*4 {
		t.Fatalf("tried %d cases", tried)
	}
}

func TestR1ReadsSerializedR2AndPreUpgradeFixtures(t *testing.T) {
	// Serialized R2 heartbeat record decoded and applied without PR 1b types.
	ep := "ep<1>-\U0001F600"
	wantCounts := record.Counts{CacheCreationInputTokens: 1, CacheReadInputTokens: 2, InputTokens: 3, OutputTokens: 4, PriceTierInputTokens: 5, ReasoningTokens: 6}
	hbHash := base64.StdEncoding.EncodeToString(sum("r2@1"))
	hbUsage := base64.StdEncoding.EncodeToString([]byte(`{"tokens":7}`))
	hbBasis := base64.StdEncoding.EncodeToString([]byte("terms"))
	rawHB := fmt.Sprintf(
		`{"v":1,"lease":"lease-1","epoch":1,"seq":1,"kind":"hb","a":"a1","est":100,"first":true,"basis":%q,"hb":{"gseq":1,"hash":%q,"usage":%q,"run":7,"deadline":"2026-10-08T12:01:00Z","counts":{"cache_creation_input_tokens":1,"cache_read_input_tokens":2,"input_tokens":3,"output_tokens":4,"price_tier_input_tokens":5,"reasoning_tokens":6},"endpoint":%s}}`,
		hbBasis, hbHash, hbUsage, string(encoded(ep)),
	)
	decHB, err := record.Decode([]byte(rawHB))
	if err != nil {
		t.Fatalf("Decode R2 hb: %v", err)
	}
	l := load(t, "open")
	apply(t, l, Applied, decHB)
	storedHold := l.Request().PutHolds[0]

	// Reload wrapped tr_lease_hold and apply serialized R2 hand-off chunk + manifest.
	hoChunk := fmt.Sprintf(
		`[{"a":"a2","est":100,"deadline":"2026-10-08T12:01:00Z","boot":%q,"hb":{"gseq":1,"hash":%q,"usage":%q,"run":7,"deadline":"2026-10-08T12:01:00Z","counts":{"cache_creation_input_tokens":1,"cache_read_input_tokens":2,"input_tokens":3,"output_tokens":4,"price_tier_input_tokens":5,"reasoning_tokens":6},"endpoint":%s},"snap":1,"basis":%q}]`,
		base64.StdEncoding.EncodeToString(boot), hbHash, hbUsage, string(encoded(ep)), hbBasis,
	)
	rawHO := fmt.Sprintf(`{"v":1,"lease":"lease-1","epoch":1,"seq":2,"kind":"handoff","holds":%s}`, hoChunk)
	decHO, err := record.Decode([]byte(rawHO))
	if err != nil {
		t.Fatalf("Decode R2 handoff: %v", err)
	}
	apply(t, l, Applied, decHO)
	chunkRow := l.Request().PutChunks[0]

	ld := loaded("open")
	ld.Lease.AppliedSeq = 2
	ld.Holds = []store.HoldRow{storedHold}
	ld.Chunks = []store.Chunk{chunkRow}
	l2, err := Load(ref, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_ = l2.LoadWinners(ld.Lease, nil)
	man := manifestRec(3, digestOf(t, decHO.Holds...), 2)
	apply(t, l2, Applied, man)
	if _, _, gotEP, err := record.DecodeHoldUsage(l2.holds["a2"].row.SnapshotUsage); err != nil || gotEP != ep {
		t.Fatalf("reloaded R2 handoff hold a2: ep=%q err=%v", gotEP, err)
	}

	// Owner reap preserves counts/endpoint; drain reap unwraps reapRecord and Work.
	reap1 := owner(4, record.Reap)
	reap1.Auth, reap1.Estimate, reap1.Charge, reap1.SnapshotSeq, reap1.Digest = "a1", 100, 7, 1, sum("rp1")
	apply(t, l2, Applied, reap1)
	var w1 Work
	_ = json.Unmarshal(l2.Request().Winners[0].Work, &w1)
	if w1.Counts == nil || *w1.Counts != wantCounts || w1.Endpoint != ep {
		t.Fatalf("R1 owner reap work = %+v", w1)
	}

	cs := &captureReapStore{}
	recs := &fakeRecords{}
	rt, err := New(Config{Store: cs, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 1,
		Retry: time.Millisecond, Grace: time.Minute, MaxLife: 5 * time.Minute, Records: recs, Wait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	if !rt.reap(context.Background(), &held{id: ref.LeaseID, ref: ref, lease: l2}, l2.holds["a2"].row, start.Add(5*time.Minute)) {
		t.Fatal("rt.reap returned false")
	}
	var rr reapRecord
	if err := json.Unmarshal(recs.data[0], &rr); err != nil {
		t.Fatal(err)
	}
	if string(rr.Usage) != `{"tokens":7}` || rr.Counts == nil || *rr.Counts != wantCounts || rr.Endpoint != ep {
		t.Fatalf("R1 reapRecord = %+v (usage=%q)", rr, rr.Usage)
	}
	ldDr := loaded("draining")
	ldDr.Lease.AppliedSeq = 3
	ldDr.Lease.BoundarySeq = spanner.NullInt64{Int64: 3, Valid: true}
	ldDr.Holds = []store.HoldRow{l2.holds["a2"].row}
	lDr, err := Load(ref, ldDr, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := lDr.ApplyRow(store.DrainRow{
		AuthorizationID: "a2", RecordID: "reap-a2", Kind: "reap", Charge: 7, Estimate: 100,
		Digest: cs.rows[0].Digest, Money: cs.rows[0].Money, Cause: "reap",
		SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
	}); err != nil {
		t.Fatal(err)
	}
	var w2 Work
	_ = json.Unmarshal(lDr.Request().Winners[0].Work, &w2)
	if w2.Counts == nil || *w2.Counts != wantCounts || w2.Endpoint != ep || w2.SnapshotSeq != 1 {
		t.Fatalf("R1 drain reap work = %+v", w2)
	}

	// Malformed R2 tr_lease_handoff chunk (half-set counts) is discarded on Load as partial.
	badChunk := fmt.Sprintf(
		`[{"a":"a3","est":100,"deadline":"2026-10-08T12:01:00Z","boot":%q,"hb":{"gseq":1,"hash":%q,"usage":%q,"run":7,"deadline":"2026-10-08T12:01:00Z","counts":{"cache_creation_input_tokens":1,"cache_read_input_tokens":2,"input_tokens":3,"output_tokens":4,"price_tier_input_tokens":5,"reasoning_tokens":6}},"snap":1,"basis":%q}]`,
		base64.StdEncoding.EncodeToString(boot), hbHash, hbUsage, hbBasis,
	)
	ldBad := loaded("open")
	ldBad.Chunks = []store.Chunk{{Seq: 1, Holds: []byte(badChunk)}}
	lBad, err := Load(ref, ldBad, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := lBad.chunks[1]; ok {
		t.Fatal("malformed R2 handoff chunk unexpectedly loaded")
	}

	// Serialized R2 tr_lease_winners pack plus pre-upgrade Work/dueReap/reapRecord fixtures.
	fake, client := storetest.StartFakeSpanner(t)
	s, err := store.New(client, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000, RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	r2Pack := fmt.Sprintf(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":7,"record_id":"o4","work":%s}]}`, string(l2.Request().Winners[0].Work))
	fake.SetHandlers(storetest.FakeHandlers{
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			meta := fake.BeginMetadata(req.GetTransaction(), []*sppb.StructType_Field{
				storetest.Field("commit_version", sppb.TypeCode_INT64),
				storetest.Field("pack", sppb.TypeCode_BYTES),
				storetest.Field("winner_count", sppb.TypeCode_INT64),
				storetest.Field("work_done_at", sppb.TypeCode_TIMESTAMP),
			})
			meta.Transaction.ReadTimestamp = timestamppb.New(start)
			return storetest.SendRows(stream, meta, [][]*structpb.Value{{
				storetest.Int64Val(1), storetest.BytesVal([]byte(r2Pack)), storetest.Int64Val(1), storetest.NullVal(),
			}}, nil)
		},
	})
	packs, _, err := s.LoadWinners(context.Background(), ref)
	if err != nil || len(packs) != 1 || len(packs[0].Winners) != 1 {
		t.Fatalf("LoadWinners R2 pack: %+v %v", packs, err)
	}
	var wp Work
	if err := json.Unmarshal(packs[0].Winners[0].Work, &wp); err != nil || wp.Counts == nil || *wp.Counts != wantCounts || wp.Endpoint != ep {
		t.Fatalf("R2 pack work decode: %+v %v", wp, err)
	}

	// Pre-upgrade serialized fixtures (Work, dueReap without v, reapRecord with and without boot).
	var preWork pendingWork
	if err := json.Unmarshal([]byte(`{"v":1,"est":100,"digest":"`+hbHash+`","snap":2}`), &preWork); err != nil || preWork.V != 1 || len(preWork.Digest) != 32 {
		t.Fatalf("pre-upgrade Work: %+v %v", preWork, err)
	}
	preDue := []byte(`{"a":"a1","lease":"lease-1","est":100,"charge":7,"usage":10,"snap":1,"gseq":1,"hash":"` + hbHash + `","basis":"` + hbBasis + `","boot":"` + base64.StdEncoding.EncodeToString(boot) + `","deadline":"2026-10-08T12:01:00Z"}`)
	if !bytes.Equal(bootOf(preDue), boot) {
		t.Fatalf("pre-upgrade dueReap boot = %q", bootOf(preDue))
	}
	preReapNoBoot := []byte(`{"v":1,"lease":"lease-1","a":"a1","est":100,"charge":0,"at":"2026-10-08T12:05:00Z"}`)
	preReapWithBoot := []byte(`{"v":1,"lease":"lease-1","a":"a1","est":100,"charge":0,"at":"2026-10-08T12:05:00Z","boot":"` + base64.StdEncoding.EncodeToString(boot) + `"}`)
	if bootOf(preReapNoBoot) != nil || !bytes.Equal(bootOf(preReapWithBoot), boot) {
		t.Fatalf("pre-upgrade reapRecord boot mismatch")
	}
}

func TestLegacyToWrappedTransitionAndCapacity(t *testing.T) {
	const n = 100
	refA := store.LeaseRef{Workspace: "ws-a", LeaseID: "lease-a"}
	refB := store.LeaseRef{Workspace: "ws-b", LeaseID: "lease-b"}
	maxCounts := maxCountsValue()
	worstEP := strings.Repeat("\x1c", 128)

	legacyHolds := make([]store.HoldRow, n)
	for i := range n {
		auth := fmt.Sprintf("a-%03d", i)
		legacyHolds[i] = store.HoldRow{
			AuthorizationID: auth, Estimate: 100, Deadline: deadline, Listed: true,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum(auth + "@1"),
			SnapshotUsage: []byte(`{"tokens":1}`), RunningCharge: spanner.NullInt64{Int64: 5, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true}, ReapBasis: []byte("terms"), Boot: boot,
		}
	}
	ld := store.Loaded{
		Lease: store.Lease{
			Ref: refA, State: "open", Granted: 100000, Allocation: 100000, CommitVersion: 1,
			AppliedSeq: 1, HoldsListedSeq: spanner.NullInt64{Int64: 1, Valid: true},
		},
		Holds: legacyHolds,
	}
	l, err := Load(refA, ld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_ = l.LoadWinners(ld.Lease, nil)

	// Legacy-to-legacy baseline size when all n holds change.
	lLeg, _ := Load(refA, ld, 2*time.Second)
	for i := range n {
		r := hb(int64(2+i), fmt.Sprintf("a-%03d", i), 2, 6)
		r.Lease = refA.LeaseID
		r.Snapshot.Usage = []byte(`{"tokens":2}`)
		apply(t, lLeg, Applied, r)
	}
	legacyBytes := lLeg.Request().WriteBytes(lLeg.packBytes())

	// Every hold changes at once from legacy to worst-case wrapped (1077 B).
	for i := range n {
		r := hb(int64(2+i), fmt.Sprintf("a-%03d", i), 2, 6)
		r.Lease = refA.LeaseID
		r.Snapshot.Usage = fmt.Appendf(nil, `{"tokens":%d}`, math.MaxInt64)
		r.Snapshot.Counts, r.Snapshot.Endpoint = maxCounts, worstEP
		apply(t, l, Applied, r)
	}
	assertIncrementalExact(t, l, "all wrapped")
	req := l.Request()
	if len(req.PutHolds) != n {
		t.Fatalf("PutHolds len = %d, want %d", len(req.PutHolds), n)
	}
	for _, h := range req.PutHolds {
		if len(h.SnapshotUsage) != record.MaxWrappedUsageBytes {
			t.Fatalf("hold %s usage len = %d, want %d", h.AuthorizationID, len(h.SnapshotUsage), record.MaxWrappedUsageBytes)
		}
	}
	wrappedBytes := req.WriteBytes(l.packBytes())
	if wrappedBytes <= legacyBytes {
		t.Fatalf("wrappedBytes %d did not exceed legacyBytes %d", wrappedBytes, legacyBytes)
	}
	if wantMut := store.LeaseBaseWriteMutations + n*store.HoldWriteMutations; req.WriteMutations() != wantMut {
		t.Fatalf("WriteMutations = %d, want %d", req.WriteMutations(), wantMut)
	}

	// Verify 14 supplied columns per tr_lease_hold InsertOrUpdate mutation via fake Spanner.
	fake, s := newFakeAuditorStore(t)
	addFakeLease(fake, refA, ld.Lease, []fakeDonorRow{{shard: 0, alloc: 100000}}, 1)
	if res, _, err := s.Commit(context.Background(), []store.CommitRequest{req}); err != nil || len(res) != 1 || res[0].Refused != "" {
		t.Fatalf("Commit wrapped holds: res=%+v err=%v", res, err)
	}
	holdRowsMutated := 0
	for _, mut := range fake.Commits()[0].GetMutations() {
		iu := mut.GetInsertOrUpdate()
		if iu == nil || iu.GetTable() != "tr_lease_hold" {
			continue
		}
		if len(iu.GetColumns()) != 14 {
			t.Fatalf("tr_lease_hold supplied columns = %d, want 14", len(iu.GetColumns()))
		}
		holdRowsMutated += len(iu.GetValues())
	}
	if holdRowsMutated != n {
		t.Fatalf("tr_lease_hold mutated rows = %d, want %d", holdRowsMutated, n)
	}
	if err := l.Committed(store.CommitResult{Ref: refA, NewVersion: 2, State: "open"}); err != nil {
		t.Fatal(err)
	}

	// Repeated unchanged manifest on already-listed lease emits 0 PutHolds and HoldsListedSeq == nil.
	heldHolds := make([]record.HeldHold, n)
	for i := range n {
		auth := fmt.Sprintf("a-%03d", i)
		r := hb(int64(2+i), auth, 2, 6)
		r.Snapshot.Usage = fmt.Appendf(nil, `{"tokens":%d}`, math.MaxInt64)
		r.Snapshot.Counts, r.Snapshot.Endpoint = maxCounts, worstEP
		heldHolds[i] = record.HeldHold{Auth: auth, Estimate: 100, Deadline: deadline, Boot: boot,
			SnapshotSeq: int64(2 + i), Basis: []byte("terms"), Snapshot: r.Snapshot}
	}
	ch := chunkRec(int64(2+n), heldHolds...)
	ch.Lease = refA.LeaseID
	mn := manifestRec(int64(3+n), digestOf(t, heldHolds...), int64(2+n))
	mn.Lease = refA.LeaseID
	apply(t, l, Applied, ch, mn)
	manReq := l.Request()
	if len(manReq.PutHolds) != 0 || manReq.HoldsListedSeq != nil {
		t.Fatalf("unchanged manifest emitted PutHolds=%d HoldsListedSeq=%v, want 0 and nil", len(manReq.PutHolds), manReq.HoldsListedSeq)
	}
	if err := l.Committed(store.CommitResult{Ref: refA, NewVersion: 3, State: "open"}); err != nil {
		t.Fatal(err)
	}

	// Wrapped-to-legacy clearing emits every hold back as {"tokens":2} with smaller WriteBytes.
	for i := range n {
		r := hb(int64(4+n+i), fmt.Sprintf("a-%03d", i), 3, 7)
		r.Lease = refA.LeaseID
		r.Snapshot.Usage = []byte(`{"tokens":2}`)
		apply(t, l, Applied, r)
	}
	clrReq := l.Request()
	if len(clrReq.PutHolds) != n || clrReq.WriteBytes(l.packBytes()) != legacyBytes {
		t.Fatalf("wrapped-to-legacy: len=%d bytes=%d, want %d and %d", len(clrReq.PutHolds), clrReq.WriteBytes(l.packBytes()), n, legacyBytes)
	}
	for _, h := range clrReq.PutHolds {
		if string(h.SnapshotUsage) != `{"tokens":2}` {
			t.Fatalf("hold %s not cleared: %q", h.AuthorizationID, h.SnapshotUsage)
		}
	}

	// commitAll splits neighbor lease B at maxCommitBytes when lease A's holds are wrapped.
	makeNeighbor := func() *Lease {
		lb, _ := Load(refB, store.Loaded{Lease: store.Lease{Ref: refB, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 1}}, 2*time.Second)
		nr := hb(1, "b1", 1, 1)
		nr.Lease = refB.LeaseID
		apply(t, lb, Applied, nr)
		return lb
	}
	neighborBytes := makeNeighbor().Request().WriteBytes(emptyPackBytes)
	splitCap := wrappedBytes + neighborBytes - 1
	if legacyBytes+neighborBytes > splitCap {
		t.Fatalf("test setup: legacy batch %d exceeds splitCap %d", legacyBytes+neighborBytes, splitCap)
	}
	runBatch := func(capBytes int, wrapped bool) int {
		ms := newMemStore()
		ms.addLease(ld.Lease)
		ms.addLease(store.Lease{Ref: refB, State: "open", Granted: 1000, Allocation: 1000, CommitVersion: 1})
		rt, _, _ := newOfflineRuntime(t, ms, &fakeClock{t: start}, func(c *Config) {
			c.MaxBatch = 10
			c.maxCommitBytes = capBytes
		})
		la, _ := Load(refA, ld, 2*time.Second)
		for i := range n {
			r := hb(int64(2+i), fmt.Sprintf("a-%03d", i), 2, 6)
			r.Lease = refA.LeaseID
			if wrapped {
				r.Snapshot.Usage = fmt.Appendf(nil, `{"tokens":%d}`, math.MaxInt64)
				r.Snapshot.Counts, r.Snapshot.Endpoint = maxCounts, worstEP
			} else {
				r.Snapshot.Usage = []byte(`{"tokens":2}`)
			}
			apply(t, la, Applied, r)
		}
		ha := rt.held(refA.LeaseID)
		ha.ref, ha.lease = refA, la
		hbHeld := rt.held(refB.LeaseID)
		hbHeld.ref, hbHeld.lease = refB, makeNeighbor()
		return rt.commitAll(context.Background())
	}
	if got := runBatch(splitCap, true); got != 2 {
		t.Fatalf("wrapped commitAll at splitCap = %d commits, want 2", got)
	}
	if got := runBatch(splitCap+1, true); got != 1 {
		t.Fatalf("control: wrapped commitAll at splitCap+1 = %d commits, want 1", got)
	}
	if got := runBatch(splitCap, false); got != 1 {
		t.Fatalf("control: legacy commitAll at splitCap = %d commits, want 1", got)
	}
}

// TestApplyRowRequiresLoadedWinners checks that a member refuses drain-log rows
// until its stored winners are loaded, even after S is stored.
func TestApplyRowRequiresLoadedWinners(t *testing.T) {
	l := load(t, "open")
	lease := loaded("draining").Lease
	if err := l.Drained(lease); err != nil {
		t.Fatal(err)
	}
	if got, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil || got != Applied {
		t.Fatalf("fence tick: %v %v", got, err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	row := store.DrainRow{
		AuthorizationID: "a", RecordID: "d1", Kind: "settle", Charge: 5, Estimate: 10,
		Digest: sum("full d1"), Money: []byte(`{"m":1}`), Cause: "past_cutoff",
	}
	if err := l.ApplyRow(row); err == nil {
		t.Fatal("ApplyRow succeeded before stored winners were loaded")
	}
	packs := []store.Pack{{CommitVersion: 1, Winners: []store.Winner{{AuthorizationID: "a", Kind: "refund", RecordID: "o1"}}}}
	if err := l.LoadWinners(lease, packs); err != nil {
		t.Fatal(err)
	}
	if err := l.ApplyRow(row); err != nil {
		t.Fatalf("ApplyRow after LoadWinners: %v", err)
	}
	if got := l.Request().Winners; len(got) != 0 {
		t.Fatalf("drain row overwrote stored winner: %+v", got)
	}
}

// TestDecidedHoldLeavesOpenHolds checks that deciding a hold removes it from
// openHolds so it is not reaped later.
func TestDecidedHoldLeavesOpenHolds(t *testing.T) {
	t.Run("owner_terminal", func(t *testing.T) {
		l := load(t, "open")
		apply(t, l, Applied, hb(1, "a", 1, 10), settle(2, "a", 40, 0))
		if holds := l.openHolds(); len(holds) != 0 {
			t.Fatalf("open holds after owner settle: %+v", holds)
		}
	})
	t.Run("drain_row", func(t *testing.T) {
		l := load(t, "draining")
		apply(t, l, Applied, hb(1, "a", 1, 10))
		if got, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil || got != Applied {
			t.Fatalf("fence tick: %v %v", got, err)
		}
		if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
			t.Fatal(err)
		}
		row := store.DrainRow{
			AuthorizationID: "a", RecordID: "d1", Kind: "settle", Charge: 5, Estimate: 10,
			Digest: sum("full d1"), Money: []byte(`{"m":1}`), Cause: "past_cutoff",
		}
		if err := l.ApplyRow(row); err != nil {
			t.Fatalf("ApplyRow: %v", err)
		}
		if holds := l.openHolds(); len(holds) != 0 {
			t.Fatalf("open holds after drain settle: %+v", holds)
		}
	})
}

// TestMemberStagesDrainSettleSeq verifies that ApplyRow stages winning
// drain-log settles by each hold's last heartbeat sequence before dropping the
// hold, ignores owner settles, losing settles, non-settle rows, and preflight
// rejections, and clears staged counts on accepted Committed or fresh Load.
func TestMemberStagesDrainSettleSeq(t *testing.T) {
	st := loaded("draining")
	st.Holds = []store.HoldRow{
		{
			AuthorizationID: "h-null",
			Estimate:        100,
			Deadline:        deadline,
			Listed:          true,
			Boot:            boot,
		},
		{
			AuthorizationID:  "h-neg",
			Estimate:         100,
			Deadline:         deadline,
			Listed:           true,
			SnapshotSeq:      spanner.NullInt64{Int64: -3, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 1, Valid: true},
			RunningCharge:    spanner.NullInt64{Int64: 10, Valid: true},
			Boot:             boot,
		},
	}
	l, err := Load(ref, st, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if l.drainSettleSeq != (drainSeqCounts{}) {
		t.Fatalf("fresh Load had staged counts: %+v", l.drainSettleSeq)
	}

	// Owner heartbeats, hand-off holds, and an owner settle must not stage
	// drain settle counts.
	manifestHolds := []record.HeldHold{
		{Auth: "h-manifest-0", Estimate: 100, Deadline: deadline, Boot: boot},
		{
			Auth: "h-manifest-7", Estimate: 100, Deadline: deadline, Boot: boot,
			Snapshot: &record.Snapshot{
				GatewaySeq: 7, Hash: sum("h-manifest-7@7"),
				Usage: []byte(`{"tokens":7}`), Running: 25, Deadline: deadline,
			},
			SnapshotSeq: 1, Basis: []byte("terms"),
		},
	}
	apply(t, l, Applied,
		hb(1, "h-1", 1, 10),
		hb(2, "h-2", 1, 10), hb(3, "h-2", 2, 20),
		hb(4, "h-9", 1, 10), hb(5, "h-9", 9, 20),
		hb(6, "h-10", 1, 10), hb(7, "h-10", 10, 20),
		hb(8, "h-100", 1, 10), hb(9, "h-100", 100, 20),
		hb(10, "h-owner", 1, 10), hb(11, "h-owner", 5, 20), settle(12, "h-owner", 50, 0),
		hb(13, "h-refund", 1, 10), hb(14, "h-refund", 3, 20),
		hb(15, "h-reap", 1, 10), hb(16, "h-reap", 4, 20),
		chunkRec(17, manifestHolds...),
		manifestRec(18, digestOf(t, manifestHolds...), 17),
	)
	if got, err := l.Apply(tick(1, fence.Add(time.Hour)), start); err != nil || got != Applied {
		t.Fatalf("fence tick: %v %v", got, err)
	}
	if l.drainSettleSeq != (drainSeqCounts{}) {
		t.Fatalf("owner records staged drain settle counts: %+v", l.drainSettleSeq)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}

	drainSettle := func(auth, id string) store.DrainRow {
		return store.DrainRow{
			AuthorizationID: auth, RecordID: id, Kind: "settle", Charge: 10, Estimate: 100,
			Digest: sum(id), Money: []byte(`{"m":1}`), Cause: "past_cutoff",
		}
	}
	for _, row := range []store.DrainRow{
		drainSettle("h-absent", "d-absent"),
		drainSettle("h-null", "d-null"),
		drainSettle("h-neg", "d-neg"),
		drainSettle("h-manifest-0", "d-manifest-0"),
		drainSettle("h-1", "d-1"),
		drainSettle("h-2", "d-2"),
		drainSettle("h-manifest-7", "d-manifest-7"),
		drainSettle("h-9", "d-9"),
		drainSettle("h-10", "d-10"),
		drainSettle("h-100", "d-100"),
		// Duplicate drain settle for an already-decided hold counts nothing.
		drainSettle("h-1", "d-1-dup"),
		// Drain settle for a hold decided by the owner counts nothing.
		drainSettle("h-owner", "d-owner-dup"),
		// Refund wins, then a losing drain settle arrives: neither counts.
		{
			AuthorizationID: "h-refund", RecordID: "d-refund", Kind: "refund",
			Estimate: 100, Money: []byte(`{"m":1}`), Cause: "past_cutoff",
		},
		drainSettle("h-refund", "d-refund-lose"),
		// Reap is not a settle and counts nothing.
		{
			AuthorizationID: "h-reap", RecordID: "reap-h-reap", Kind: "reap",
			Charge: 20, Estimate: 100, Digest: sum("reap-h-reap"),
			Money: []byte(`{"m":1}`), Cause: "reap",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 16, Valid: true},
		},
	} {
		if err := l.ApplyRow(row); err != nil {
			t.Fatalf("ApplyRow(%s): %v", row.RecordID, err)
		}
	}

	want := drainSeqCounts{seq0: 4, seq1: 1, seq2To9: 3, seq10Plus: 2}
	if l.drainSettleSeq != want {
		t.Fatalf("staged drainSettleSeq = %+v, want %+v", l.drainSettleSeq, want)
	}

	// A drain settle rejected by preflight leaves staged counts unchanged.
	l.maxPackBytes = l.packBytes()
	if err := l.ApplyRow(drainSettle("h-full", "d-full")); !errors.Is(err, ErrPackFull) {
		t.Fatalf("ApplyRow over pack budget err = %v, want ErrPackFull", err)
	}
	if l.drainSettleSeq != want {
		t.Fatalf("staged drainSettleSeq after ErrPackFull = %+v, want %+v", l.drainSettleSeq, want)
	}

	// A refused commit returns ErrReread; an accepted commit clears staged counts.
	if err := l.Committed(store.CommitResult{Ref: ref, Refused: store.RefusedVersion}); !errors.Is(err, ErrReread) {
		t.Fatalf("refused Committed err = %v, want ErrReread", err)
	}
	if err := l.Committed(store.CommitResult{Ref: ref, NewVersion: 5, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	if l.drainSettleSeq != (drainSeqCounts{}) {
		t.Fatalf("staged drainSettleSeq not cleared after Committed: %+v", l.drainSettleSeq)
	}
}
