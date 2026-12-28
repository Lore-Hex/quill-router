package store

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// wonLease grants a lease with a lease ID an authorization can name, and
// commits the given winners, or a zero-charge refund if none are given, in
// one pack.
func wonLease(t *testing.T, s *Store, winners ...Winner) LeaseRef {
	t.Helper()
	req := grantOf(seedWorkspace(t, 100), 30)
	req.LeaseID = NewLeaseID()
	if got, err := s.Grant(context.Background(), req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	ref := LeaseRef{req.Workspace, req.LeaseID}
	var money []MoneyOp
	for _, w := range winners {
		money = append(money, Book(w.Charge, 0))
	}
	if len(winners) == 0 {
		a, err := NewAuthorizationID(ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		winners = []Winner{{AuthorizationID: a, Kind: "refund", RecordID: "o1"}}
	}
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: money, Winners: winners})
	return ref
}

func TestStagedRecordsJoinByAuthorizationAndDigest(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := wonLease(t, s)
	a, _ := NewAuthorizationID(ref.LeaseID)
	stage := func(ref LeaseRef, digest, body string) {
		t.Helper()
		if err := s.StageRecord(ctx, StagedRecord{AuthorizationID: a, Digest: []byte(digest), Ref: ref, Body: []byte(body),
			MessageID: "m-" + digest, PublishTime: time.Now()}); err != nil {
			t.Fatal(err)
		}
	}
	stage(ref, "original", "full")
	stage(ref, "original", "full")
	stage(ref, "compacted", "retry")
	got, ok, err := s.ReadStaged(ctx, a, []byte("compacted"))
	if err != nil || !ok || string(got.Body) != "retry" {
		t.Fatalf("the compacted copy: %+v %v %v", got, ok, err)
	}
}

// TestStagedRecordsAreReadManyAtOnce: ReadStagedBatch reads, in one call,
// the staged record of each authorization and digest there is one for, as
// ReadStaged reads each: a compacted copy is not the original, and an
// authorization staged under another digest, or not staged at all, has no
// answer. A key given twice is answered once, none reads nothing, and more
// than MaxReadStaged are refused.
func TestStagedRecordsAreReadManyAtOnce(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := wonLease(t, s)
	var keys []StagedKey
	want := map[string]StagedRecord{}
	for i := range 3 {
		a, _ := NewAuthorizationID(ref.LeaseID)
		r := StagedRecord{AuthorizationID: a, Digest: []byte("original"), Ref: ref, Body: []byte("full " + a),
			MessageID: "m-" + a, PublishTime: time.Now().UTC().Truncate(time.Microsecond)}
		if err := s.StageRecord(ctx, r); err != nil {
			t.Fatal(err)
		}
		if i == 0 {
			compacted := r
			compacted.Digest, compacted.Body = []byte("compacted"), []byte("retry")
			if err := s.StageRecord(ctx, compacted); err != nil {
				t.Fatal(err)
			}
		}
		keys = append(keys, StagedKey{a, r.Digest})
		want[a] = r
	}
	other, _ := NewAuthorizationID(ref.LeaseID)
	asked := append(slices.Clone(keys), keys[1], StagedKey{keys[2].AuthorizationID, []byte("another")},
		StagedKey{other, []byte("original")})
	got, err := s.ReadStagedBatch(ctx, asked...)
	if err != nil || len(got) != len(keys) {
		t.Fatalf("read %d records, %v; want %d", len(got), err, len(keys))
	}
	for _, r := range got {
		w, ok := want[r.AuthorizationID]
		if !ok || string(r.Digest) != "original" || string(r.Body) != string(w.Body) || r.Ref != ref ||
			r.MessageID != w.MessageID || !r.PublishTime.Equal(w.PublishTime) {
			t.Fatalf("read %+v, want %+v", r, w)
		}
		one, ok, err := s.ReadStaged(ctx, r.AuthorizationID, r.Digest)
		if !ok || err != nil || !reflect.DeepEqual(one, r) {
			t.Fatalf("ReadStaged reads %+v %v %v, ReadStagedBatch %+v", one, ok, err, r)
		}
		delete(want, r.AuthorizationID)
	}
	// As many as a size has room for, one at the least, and whether it read all there
	// was to read.
	one := len("full ") + len(keys[0].AuthorizationID)
	for _, c := range []struct {
		size, n int
		more    bool
	}{{1, 1, true}, {one, 1, true}, {2*one - 1, 1, true}, {2 * one, 2, true}, {3*one - 1, 2, true}, {3 * one, 3, false}} {
		got, more, err := s.ReadStagedUpTo(ctx, c.size, asked...)
		if err != nil || len(got) != c.n || more != c.more {
			t.Errorf("%d bytes: read %d records, more %v, %v, want %d and %v", c.size, len(got), more, err, c.n, c.more)
		}
	}
	if got, more, err := s.ReadStagedUpTo(ctx, 1, keys[0]); err != nil || len(got) != 1 || more {
		t.Errorf("one long record: read %d, more %v, %v", len(got), more, err)
	}
	// An array's member can be null in Spanner.
	if _, err := s.client.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_lease_staged", map[string]any{
		"authorization_id": keys[0].AuthorizationID, "record_digest": keys[0].Digest,
		"origins": []spanner.NullString{{}, {StringVal: "drain", Valid: true}, {}}})}); err != nil {
		t.Fatal(err)
	}
	if got, err := s.ReadStagedBatch(ctx, keys[0]); err != nil || len(got) != 1 || !slices.Equal(got[0].Origins, []string{"drain"}) {
		t.Errorf("with a null origin: %+v, %v", got, err)
	}
	if got, err := s.ReadStagedBatch(ctx); got != nil || err != nil {
		t.Fatalf("no keys: %v %v", got, err)
	}
	if _, err := s.ReadStagedBatch(ctx, make([]StagedKey, MaxReadStaged+1)...); err == nil {
		t.Fatal("more than MaxReadStaged read at once")
	}
}

// TestRetiredStagedReadsWhatNothingNeeds: the staged records of a lease that
// has retired, closed with every pack's work done, or whose row is gone are
// read, and DropStaged drops them; those of a lease open, or closed with a
// pack's work pending, are not read (§4.9).
func TestRetiredStagedReadsWhatNothingNeeds(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	stage := func(ref LeaseRef) StagedKey {
		t.Helper()
		a, err := NewAuthorizationID(ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		k := StagedKey{AuthorizationID: a, Digest: []byte("d")}
		if err := s.StageRecord(ctx, StagedRecord{AuthorizationID: a, Digest: k.Digest, Ref: ref, Body: []byte("full"),
			MessageID: "m", PublishTime: time.Now()}); err != nil {
			t.Fatal(err)
		}
		return k
	}
	// Each is staged before its lease retires or goes, since nothing is
	// staged after.
	open, pending, retired, gone := wonLease(t, s), wonLease(t, s), wonLease(t, s), wonLease(t, s)
	kept := []StagedKey{stage(open), stage(pending)}
	dropped := []StagedKey{stage(retired), stage(gone)}
	execLease(t, pending, closeIt)
	execLease(t, retired, closeIt)
	if ok, err := s.MarkPackDone(ctx, retired, 1); err != nil || !ok {
		t.Fatalf("marking the retired lease's pack done: %v %v", ok, err)
	}
	execLease(t, gone, `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`)
	// The database is the package's: other tests' records may be read too.
	seen := map[string]bool{}
	for {
		keys, err := s.RetiredStaged(ctx, MaxDropStaged)
		if err != nil {
			t.Fatal(err)
		}
		for _, k := range keys {
			seen[k.AuthorizationID] = true
		}
		if err := s.DropStaged(ctx, keys...); err != nil {
			t.Fatal(err)
		}
		if len(keys) < MaxDropStaged {
			break
		}
	}
	for _, k := range kept {
		if _, ok, err := s.ReadStaged(ctx, k.AuthorizationID, k.Digest); seen[k.AuthorizationID] || !ok || err != nil {
			t.Fatalf("a record a pending pack may need: read %v, kept %v %v", seen[k.AuthorizationID], ok, err)
		}
	}
	for _, k := range dropped {
		if _, ok, err := s.ReadStaged(ctx, k.AuthorizationID, k.Digest); !seen[k.AuthorizationID] || ok || err != nil {
			t.Fatalf("a record nothing needs: read %v, kept %v %v", seen[k.AuthorizationID], ok, err)
		}
	}
	if err := s.DropStaged(ctx, make([]StagedKey, MaxDropStaged+1)...); err == nil {
		t.Fatal("more staged records dropped at once than a commit holds")
	}
}

// TestNothingIsStagedForALeaseRetiredOrGone: a lease closed with a pack's
// work pending takes a staged record; once the pack's work is done and the
// lease retires, a redelivery of it, or another record, is refused, and so
// is one for a lease the store does not have; the records already staged
// are kept for the sweep.
func TestNothingIsStagedForALeaseRetiredOrGone(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ref := wonLease(t, s)
	a, err := NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	stage := func(ref LeaseRef, digest string) error {
		return s.StageRecord(ctx, StagedRecord{AuthorizationID: a, Digest: []byte(digest), Ref: ref, Body: []byte("full"),
			MessageID: "m-" + digest, PublishTime: time.Now()})
	}
	execLease(t, ref, closeIt)
	if err := stage(ref, "before"); err != nil {
		t.Fatalf("a record for a lease closed with its work pending: %v", err)
	}
	if ok, err := s.MarkPackDone(ctx, ref, 1); err != nil || !ok {
		t.Fatalf("the pack's work: %v %v", ok, err)
	}
	for _, digest := range []string{"before", "after"} {
		if err := stage(ref, digest); !errors.Is(err, ErrRetired) {
			t.Fatalf("%s, staged for a lease retired: %v", digest, err)
		}
	}
	if _, ok, err := s.ReadStaged(ctx, a, []byte("after")); ok || err != nil {
		t.Fatalf("a record refused was staged: %v %v", ok, err)
	}
	if _, ok, err := s.ReadStaged(ctx, a, []byte("before")); !ok || err != nil {
		t.Fatalf("the record staged before the lease retired: %v %v", ok, err)
	}
	if err := stage(LeaseRef{ref.Workspace, NewLeaseID()}, "nowhere"); !errors.Is(err, ErrNoLease) {
		t.Fatalf("a record for a lease the store does not have: %v", err)
	}
}

// TestDispositionAnswersAsTheDesignSays: from the winner, then the record,
// then released for a lease the auditor closed, else pending.
func TestDispositionAnswersAsTheDesignSays(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	req := grantOf(seedWorkspace(t, 100), 30)
	req.LeaseID = NewLeaseID()
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	ref := LeaseRef{req.Workspace, req.LeaseID}
	won, _ := NewAuthorizationID(ref.LeaseID)
	recorded, _ := NewAuthorizationID(ref.LeaseID)
	unseen, _ := NewAuthorizationID(ref.LeaseID)
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(4, 0)},
		Winners: []Winner{{AuthorizationID: won, Kind: "settle", Charge: 4, RecordID: "o1"}}})
	if err := s.WriteRecords(ctx, []LeaseRecord{{AuthorizationID: recorded, Kind: "disposition", Ref: ref, Outcome: "refunded",
		Cost: spanner.NullInt64{Int64: 0, Valid: true}, Body: []byte("{}")}}); err != nil {
		t.Fatal(err)
	}
	answer := func(a string) Disposition {
		t.Helper()
		d, err := s.Disposition(ctx, a)
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	written := func(a string) Disposition {
		t.Helper()
		d, err := s.WrittenDisposition(ctx, a)
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	none := Disposition{Outcome: "pending", From: "nowhere"}
	if d := answer(won); d.Outcome != "settled" || d.Cost.Int64 != 4 || d.From != "winner" {
		t.Fatalf("a winner's answer: %+v", d)
	}
	if d := written(won); !reflect.DeepEqual(d, none) {
		t.Fatalf("a winner's written answer before its record: %+v", d)
	}
	refunded := Disposition{Outcome: "refunded", Cost: spanner.NullInt64{Int64: 0, Valid: true}, From: "record"}
	if d := written(recorded); !reflect.DeepEqual(d, refunded) {
		t.Fatalf("a record's written answer: %+v, want %+v", d, refunded)
	}
	if d := written("gwa-not-one-of-ours"); !reflect.DeepEqual(d, none) {
		t.Fatalf("the written answer of an authorization the store cannot place: %+v", d)
	}
	if d := answer(recorded); d.Outcome != "refunded" || d.From != "record" {
		t.Fatalf("a record's answer: %+v", d)
	}
	if d := answer(unseen); d.Outcome != "pending" {
		t.Fatalf("an open lease's unseen authorization: %+v", d)
	}
	if d := answer("gwa-not-one-of-ours"); d.Outcome != "pending" {
		t.Fatalf("an authorization the store cannot place: %+v", d)
	}
	execLease(t, ref, closeIt)
	if d := answer(unseen); d.Outcome != "released" || d.From != "closed" {
		t.Fatalf("an authorization of a lease the auditor closed: %+v", d)
	}
	if d := written(unseen); !reflect.DeepEqual(d, none) {
		t.Fatalf("the written answer of one with no record: %+v", d)
	}
	execLease(t, ref, `UPDATE tr_lease SET close_kind = 'operator' WHERE workspace_id = @w AND lease_id = @l`)
	if d := answer(unseen); d.Outcome != "pending" {
		t.Fatalf("an authorization of a lease an operator closed: %+v", d)
	}
	if err := s.WriteRecords(ctx, []LeaseRecord{{AuthorizationID: recorded, Kind: "disposition", Ref: ref, Outcome: "refunded",
		Cost: spanner.NullInt64{Int64: 0, Valid: true}, Body: []byte("{}")}}); err != nil {
		t.Fatal(err)
	}
	var n int64
	err := shared.Single().Query(ctx, spanner.Statement{SQL: `SELECT COUNT(*) FROM tr_lease_record WHERE authorization_id = @a`,
		Params: map[string]any{"a": recorded}}).Do(func(r *spanner.Row) error { return r.Column(0, &n) })
	if err != nil || n != 1 {
		t.Fatalf("a record written twice: %d rows, %v", n, err)
	}
	pending, err := s.PendingPacks(ctx, PendingPack{}, 100000)
	if err != nil {
		t.Fatal(err)
	}
	found := false
	for _, p := range pending {
		found = found || p.Ref == ref
	}
	if !found {
		t.Fatal("the lease's pack with its work pending is not listed")
	}
}

// TestPendingPacksPageInKeyOrder: the sweep pages through the packs with
// work pending in key order, from the last it read, so one whose work stays
// pending holds up none after it.
func TestPendingPacksPageInKeyOrder(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := seedWorkspace(t, 1000)
	var refs []LeaseRef
	for range 3 {
		req := grantOf(ws, 10)
		if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
			t.Fatalf("the grant: %+v %v", got, err)
		}
		ref := LeaseRef{ws, req.LeaseID}
		commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 1,
			Winners: []Winner{{AuthorizationID: "a-" + req.LeaseID, Kind: "refund", RecordID: "o1"}}})
		refs = append(refs, ref)
	}
	slices.SortFunc(refs, func(a, b LeaseRef) int { return strings.Compare(a.LeaseID, b.LeaseID) })
	cursor := PendingPack{Ref: LeaseRef{Workspace: ws}}
	for _, want := range refs {
		page, err := s.PendingPacks(ctx, cursor, 1)
		if err != nil || len(page) != 1 || page[0] != (PendingPack{Ref: want, CommitVersion: 1}) {
			t.Fatalf("the page after %+v: %+v %v, want %v", cursor, page, err, want)
		}
		cursor = page[0]
	}
	// One that is done is in no page.
	if ok, err := s.MarkPackDone(ctx, refs[1], 1); err != nil || !ok {
		t.Fatalf("mark the second's: %v %v", ok, err)
	}
	page, err := s.PendingPacks(ctx, PendingPack{Ref: LeaseRef{Workspace: ws}}, 2)
	if want := []PendingPack{{Ref: refs[0], CommitVersion: 1}, {Ref: refs[2], CommitVersion: 1}}; err != nil || !slices.Equal(page, want) {
		t.Fatalf("with the second's done: %+v %v, want %v", page, err, want)
	}
}

// TestStageRecordsAnswersEachInOneTransaction: StageRecords stages, in one
// call, the records of leases that have not retired, and answers each as
// StageRecord would: a retired lease's ErrRetired, a lease with no row's
// ErrNoLease, an incomplete record's refusal. A record given twice leaves
// one row, and those it refuses are not staged.
func TestStageRecordsAnswersEachInOneTransaction(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	live, retired := wonLease(t, s), wonLease(t, s)
	if _, err := s.client.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
		[]string{"workspace_id", "lease_id", "retire_at"},
		[]any{retired.Workspace, retired.LeaseID, time.Now()})}); err != nil {
		t.Fatal(err)
	}
	missing := LeaseRef{live.Workspace, NewLeaseID()}
	record := func(ref LeaseRef, digest string) StagedRecord {
		a, err := NewAuthorizationID(ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		return StagedRecord{AuthorizationID: a, Digest: []byte(digest), Ref: ref, Body: []byte("full " + digest),
			MessageID: "m-" + digest, PublishTime: time.Now()}
	}
	first, second := record(live, "one"), record(live, "two")
	incomplete := record(live, "three")
	incomplete.MessageID = ""
	rs := []StagedRecord{first, record(retired, "four"), second, record(missing, "five"), incomplete, first}
	errs, err := s.StageRecords(ctx, rs)
	if err != nil || len(errs) != len(rs) {
		t.Fatalf("the batch: %v %v", errs, err)
	}
	if errs[0] != nil || errs[2] != nil || errs[5] != nil {
		t.Fatalf("the live lease's records: %v", errs)
	}
	if !errors.Is(errs[1], ErrRetired) || !errors.Is(errs[3], ErrNoLease) || errs[4] == nil ||
		errors.Is(errs[4], ErrRetired) || errors.Is(errs[4], ErrNoLease) {
		t.Fatalf("the refused records: %v", errs)
	}
	for _, r := range []StagedRecord{first, second} {
		got, ok, err := s.ReadStaged(ctx, r.AuthorizationID, r.Digest)
		if err != nil || !ok || string(got.Body) != string(r.Body) {
			t.Fatalf("%s: %+v %v %v", r.Digest, got, ok, err)
		}
	}
	for _, r := range []StagedRecord{rs[1], rs[3], incomplete} {
		if _, ok, err := s.ReadStaged(ctx, r.AuthorizationID, r.Digest); err != nil || ok {
			t.Fatalf("%s was staged: %v %v", r.Digest, ok, err)
		}
	}
	if errs, err := s.StageRecords(ctx, nil); errs != nil || err != nil {
		t.Fatalf("none: %v %v", errs, err)
	}
	if errs, err := s.StageRecords(ctx, []StagedRecord{incomplete}); err != nil || len(errs) != 1 || errs[0] == nil {
		t.Fatalf("only an incomplete record: %v %v", errs, err)
	}
	if _, err := s.StageRecords(ctx, make([]StagedRecord, MaxStageRecords+1)); err == nil {
		t.Fatal("more than MaxStageRecords were taken")
	}
	big := record(live, "big")
	big.Body = make([]byte, MaxStageBytes/2+1)
	if _, err := s.StageRecords(ctx, []StagedRecord{big, big}); err == nil {
		t.Fatal("more than MaxStageBytes were taken")
	}
	alone := record(live, "alone")
	alone.Body = make([]byte, MaxStageBytes+1)
	if errs, err := s.StageRecords(ctx, []StagedRecord{alone}); err != nil || errs[0] != nil {
		t.Fatalf("one record past MaxStageBytes alone: %v %v", errs, err)
	}
}

func nullBytesVal(b []byte) *structpb.Value {
	if b == nil {
		return storetest.NullVal()
	}
	return storetest.BytesVal(b)
}

func testSampleCounts() record.Counts {
	return record.Counts{
		CacheCreationInputTokens: 1,
		CacheReadInputTokens:     2,
		InputTokens:              10,
		OutputTokens:             20,
		PriceTierInputTokens:     3,
		ReasoningTokens:          4,
	}
}

func marshalTestJSON(t testing.TB, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("json.Marshal: %v", err)
	}
	return b
}

func testDigest32(label string) []byte {
	s := sha256.Sum256([]byte(label))
	return s[:]
}

func b64(b []byte) string {
	return base64.StdEncoding.EncodeToString(b)
}

func TestDecodePackStrict(t *testing.T) {
	w1 := `{"a":"gwa-1","kind":"settle","charge":5,"record_id":"o1"}`
	w2 := `{"a":"gwa-2","kind":"refund","charge":0,"record_id":"o2"}`
	twoValid := `{"v":1,"winners":[` + w1 + `,` + w2 + `]}`
	twoDupSameLen := `{"v":1,"winners":[` + w1 + `,` + strings.Replace(w2, "gwa-2", "gwa-1", 1) + `]}`
	if len(twoValid) != len(twoDupSameLen) {
		t.Fatalf("same-length fixture mismatch: %d vs %d", len(twoValid), len(twoDupSameLen))
	}

	rawFFWork := append([]byte(`{"v":1,"endpoint":"bad`), 0xff)
	rawFFWork = append(rawFFWork, []byte(`"}`)...)
	packWithRawFFWork := append([]byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o2","work":`), rawFFWork...)
	packWithRawFFWork = append(packWithRawFFWork, []byte(`}]}`)...)

	got, err := decodePackStrict([]byte(`{"v":1,"winners":[]}`), 0)
	if err != nil || len(got) != 0 {
		t.Fatalf("empty pack: %+v %v", got, err)
	}
	got, err = decodePackStrict([]byte(twoValid), 2)
	if err != nil || len(got) != 2 || got[0].AuthorizationID != "gwa-1" || got[1].AuthorizationID != "gwa-2" {
		t.Fatalf("two-winner control: %+v %v", got, err)
	}
	// An authorization decided twice in one pack still decodes: CheckWinners
	// reports it as a finding, and readPacks refuses it.
	for _, twice := range []string{twoDupSameLen,
		`{"v":1,"winners":[` + w1 + `,{"a":"gwa-\u0031","kind":"refund","charge":0,"record_id":"o2"}]}`} {
		if got, err := decodePackStrict([]byte(twice), 2); err != nil || len(got) != 2 || got[1].AuthorizationID != "gwa-1" {
			t.Fatalf("an authorization decided twice: %+v %v", got, err)
		}
	}
	allKinds := `{"v":1,"winners":[` +
		`{"a":"a1","kind":"settle","charge":1,"record_id":"o1"},` +
		`{"a":"a2","kind":"refund","charge":0,"record_id":"o2","from_drain":false},` +
		`{"a":"a3","kind":"reap","charge":2,"record_id":"o3","from_drain":true,"work":null},` +
		`{"a":"a4","kind":"release","charge":0,"record_id":"o4","work":{"counts":"bad","endpoint":"\uD800"},"extra":"\uD800"}` +
		`],"extra_outer":"ok"}`
	got, err = decodePackStrict([]byte(allKinds), 4)
	if err != nil || len(got) != 4 || !got[2].FromDrain || string(got[2].Work) != "null" || got[0].Work != nil {
		t.Fatalf("all kinds pack: %+v %v", got, err)
	}
	got, err = decodePackStrict(packWithRawFFWork, 1)
	if err != nil || len(got) != 1 || !bytes.Equal(got[0].Work, rawFFWork) {
		t.Fatalf("raw 0xff work not preserved: %+v %v", got, err)
	}
	// Mutating input after decodePackStrict does not alias w.Work.
	cp := append([]byte(nil), packWithRawFFWork...)
	got, err = decodePackStrict(cp, 1)
	if err != nil {
		t.Fatal(err)
	}
	clear(cp)
	if !bytes.Equal(got[0].Work, rawFFWork) {
		t.Fatalf("w.Work aliased input buffer: %x", got[0].Work)
	}

	rawBytes := func(parts ...any) []byte {
		var buf bytes.Buffer
		for _, p := range parts {
			switch x := p.(type) {
			case string:
				buf.WriteString(x)
			case byte:
				buf.WriteByte(x)
			}
		}
		return buf.Bytes()
	}

	bad := []struct {
		name  string
		body  []byte
		count int64
	}{
		{"count mismatch empty", []byte(`{"v":1,"winners":[]}`), 1},
		{"count mismatch extra", []byte(`{"v":1,"winners":[` + w1 + `]}`), 0},
		{"count negative", []byte(`{"v":1,"winners":[]}`), -1},
		{"count too large", []byte(twoValid), 3},
		{"kind empty", []byte(`{"v":1,"winners":[{"a":"a1","kind":"","charge":0,"record_id":"o1"}]}`), 1},
		{"kind unknown", []byte(`{"v":1,"winners":[{"a":"a1","kind":"unknown","charge":0,"record_id":"o1"}]}`), 1},
		{"kind Settle", []byte(`{"v":1,"winners":[{"a":"a1","kind":"Settle","charge":0,"record_id":"o1"}]}`), 1},
		{"kind REAP", []byte(`{"v":1,"winners":[{"a":"a1","kind":"REAP","charge":0,"record_id":"o1"}]}`), 1},
		{"kind fold", []byte(`{"v":1,"winners":[{"a":"a1","kind":"\u017fettle","charge":0,"record_id":"o1"}]}`), 1},
		{"missing charge", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","record_id":"o1"}]}`), 1},
		{"null charge", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":null,"record_id":"o1"}]}`), 1},
		{"charge -0", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":-0,"record_id":"o1"}]}`), 1},
		{"charge -1", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":-1,"record_id":"o1"}]}`), 1},
		{"charge float", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":1.0,"record_id":"o1"}]}`), 1},
		{"charge leading zero", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":01,"record_id":"o1"}]}`), 1},
		{"charge plus", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":+1,"record_id":"o1"}]}`), 1},
		{"charge string", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":"0","record_id":"o1"}]}`), 1},
		{"charge overflow", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":9223372036854775808,"record_id":"o1"}]}`), 1},
		{"missing a", []byte(`{"v":1,"winners":[{"kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"empty a", []byte(`{"v":1,"winners":[{"a":"","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"null a", []byte(`{"v":1,"winners":[{"a":null,"kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"missing kind", []byte(`{"v":1,"winners":[{"a":"a1","charge":0,"record_id":"o1"}]}`), 1},
		{"missing record_id", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0}]}`), 1},
		{"empty record_id", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":""}]}`), 1},
		{"missing v", []byte(`{"winners":[]}`), 0},
		{"v 0", []byte(`{"v":0,"winners":[]}`), 0},
		{"v 2", []byte(`{"v":2,"winners":[]}`), 0},
		{"v float", []byte(`{"v":1.0,"winners":[]}`), 0},
		{"v null", []byte(`{"v":null,"winners":[]}`), 0},
		{"missing winners", []byte(`{"v":1}`), 0},
		{"null winners", []byte(`{"v":1,"winners":null}`), 0},
		{"object winners", []byte(`{"v":1,"winners":{}}`), 0},
		{"from_drain null", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","from_drain":null}]}`), 1},
		{"from_drain int", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","from_drain":1}]}`), 1},
		{"from_drain string", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","from_drain":"true"}]}`), 1},
		{"dup v", []byte(`{"v":1,"v":1,"winners":[]}`), 0},
		{"dup winners", []byte(`{"v":1,"winners":[],"winners":[]}`), 0},
		{"dup work", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","work":{},"work":{"v":1}}]}`), 1},
		{"dup a key", []byte(`{"v":1,"winners":[{"a":"a1","a":"a1","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"dup charge key", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"charge":5,"record_id":"o1"}]}`), 1},
		{"dup kind key", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","kind":"settle","charge":0,"record_id":"o1"}]}`), 1},
		{"dup record_id key", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","record_id":"o2"}]}`), 1},
		{"dup from_drain key", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","from_drain":false,"from_drain":true}]}`), 1},
		{"case V", []byte(`{"V":1,"v":1,"winners":[]}`), 0},
		{"case Winners", []byte(`{"v":1,"Winners":[],"winners":[]}`), 0},
		{"case A", []byte(`{"v":1,"winners":[{"A":"a1","a":"a1","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"case Kind", []byte(`{"v":1,"winners":[{"a":"a1","Kind":"reap","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"case kelvin kind", []byte(`{"v":1,"winners":[{"a":"a1","\u212aind":"reap","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"case Charge", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","Charge":0,"charge":0,"record_id":"o1"}]}`), 1},
		{"case From_Drain", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","From_Drain":true}]}`), 1},
		{"case Record_ID", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"Record_ID":"o1","record_id":"o1"}]}`), 1},
		{"case Work", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","Work":{}}]}`), 1},
		{"truncated work", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","work":{`), 1},
		{"trailing token", []byte(`{"v":1,"winners":[]} {}`), 0},
		{"trailing comma", []byte(`{"v":1,"winners":[],}`), 0},
		{"utf8 bom", append([]byte{0xef, 0xbb, 0xbf}, `{"v":1,"winners":[]}`...), 0},
		{"null root", []byte(`null`), 0},
		{"array root", []byte(`[]`), 0},
		{"null winner elem", []byte(`{"v":1,"winners":[null]}`), 1},
		{"string winner elem", []byte(`{"v":1,"winners":["x"]}`), 1},
		{"raw ff outer key", rawBytes(`{"v":1,"winners":[],"k`, byte(0xff), `":1}`), 0},
		{"raw ff winner key", rawBytes(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","k`, byte(0xff), `":1}]}`), 1},
		{"raw ff outer val", rawBytes(`{"v":1,"winners":[],"k":"`, byte(0xff), `"}`), 0},
		{"raw ff winner val", rawBytes(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","k":"`, byte(0xff), `"}]}`), 1},
		{"raw ff in a", rawBytes(`{"v":1,"winners":[{"a":"a`, byte(0xff), `","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"raw ff in kind", rawBytes(`{"v":1,"winners":[{"a":"a1","kind":"`, byte(0xff), `","charge":0,"record_id":"o1"}]}`), 1},
		{"raw ff in record_id", rawBytes(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o`, byte(0xff), `"}]}`), 1},
		{"lone surrogate outer key", []byte(`{"v":1,"winners":[],"\uD800":1}`), 0},
		{"lone surrogate winner key", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o1","\uDC00":1}]}`), 1},
		{"lone surrogate a", []byte(`{"v":1,"winners":[{"a":"a\uD800","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
		{"lone surrogate kind", []byte(`{"v":1,"winners":[{"a":"a1","kind":"\uD800","charge":0,"record_id":"o1"}]}`), 1},
		{"lone surrogate record_id", []byte(`{"v":1,"winners":[{"a":"a1","kind":"reap","charge":0,"record_id":"o\uDFFF"}]}`), 1},
		{"reversed surrogate a", []byte(`{"v":1,"winners":[{"a":"\uDC00\uD800","kind":"reap","charge":0,"record_id":"o1"}]}`), 1},
	}
	for _, tc := range bad {
		if _, err := decodePackStrict(tc.body, tc.count); err == nil {
			t.Errorf("decodePackStrict accepted %q", tc.name)
		}
	}
}

func TestReadPacksAndCheckWinnersOffline(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	leaseID := NewLeaseID()
	ref := LeaseRef{Workspace: "ws-pack", LeaseID: leaseID}
	auth1, _ := NewAuthorizationID(leaseID)
	auth2, _ := NewAuthorizationID(leaseID)
	auth3, _ := NewAuthorizationID(leaseID)

	type fakePack struct {
		version int64
		body    []byte
		count   int64
	}
	var packs []fakePack
	var totalConsumed int64
	var sawReadPacksSQL, sawCheckWinnersSQL string
	var sawTags []string
	var sawAuditPriority sppb.RequestOptions_Priority

	leaseRow := Lease{
		Ref: ref, Region: "r", Owner: Owner{Node: "n", Epoch: 1}, State: "draining",
		Granted: 30, Allocation: 30, CommitVersion: 1,
		Expiry:         time.Date(2026, 10, 8, 0, 0, 0, 0, time.UTC),
		HoldsListedSeq: spanner.NullInt64{Int64: 1, Valid: true},
		BoundarySeq:    spanner.NullInt64{Int64: 1, Valid: true},
	}

	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead: func(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
			l := leaseRow
			l.Consumed = totalConsumed
			fields := make([]*sppb.StructType_Field, len(req.GetColumns()))
			vals := make([]*structpb.Value, len(req.GetColumns()))
			for i, col := range req.GetColumns() {
				tc, v := leaseCol(l, col)
				fields[i] = storetest.Field(col, tc)
				vals[i] = v
			}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), fields), [][]*structpb.Value{vals}, nil)
		},
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			sql := req.GetSql()
			meta := fake.BeginMetadata(req.GetTransaction(), nil)
			switch {
			case strings.Contains(sql, "FROM tr_lease_hold") && strings.Contains(sql, "COUNT(*)"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("holds", sppb.TypeCode_INT64),
					storetest.Field("beyond", sppb.TypeCode_INT64),
					storetest.Field("pending", sppb.TypeCode_INT64),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{
					storetest.Int64Val(0), storetest.Int64Val(0), storetest.Int64Val(1),
				}}, nil)
			case strings.Contains(sql, "FROM tr_lease_winners"):
				if strings.Contains(sql, "SELECT lease_id,") {
					sawCheckWinnersSQL = sql
					sawAuditPriority = req.GetRequestOptions().GetPriority()
					meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
						storetest.Field("lease_id", sppb.TypeCode_STRING),
						storetest.Field("commit_version", sppb.TypeCode_INT64),
						storetest.Field("pack", sppb.TypeCode_BYTES),
						storetest.Field("winner_count", sppb.TypeCode_INT64),
					}}
					var rows [][]*structpb.Value
					for _, p := range packs {
						rows = append(rows, []*structpb.Value{
							storetest.StrVal(leaseID), storetest.Int64Val(p.version),
							storetest.BytesVal(p.body), storetest.Int64Val(p.count),
						})
					}
					return storetest.SendRows(stream, meta, rows, nil)
				}
				sawReadPacksSQL = sql
				sawTags = append(sawTags, req.GetRequestOptions().GetRequestTag())
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("commit_version", sppb.TypeCode_INT64),
					storetest.Field("pack", sppb.TypeCode_BYTES),
					storetest.Field("winner_count", sppb.TypeCode_INT64),
					storetest.Field("work_done_at", sppb.TypeCode_TIMESTAMP),
				}}
				var rows [][]*structpb.Value
				for _, p := range packs {
					rows = append(rows, []*structpb.Value{
						storetest.Int64Val(p.version), storetest.BytesVal(p.body),
						storetest.Int64Val(p.count), storetest.NullVal(),
					})
				}
				return storetest.SendRows(stream, meta, rows, nil)
			case strings.Contains(sql, "FROM tr_lease@{FORCE_INDEX=tr_lease_by_id}"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("workspace_id", sppb.TypeCode_STRING),
					storetest.Field("state", sppb.TypeCode_STRING),
					storetest.Field("close_kind", sppb.TypeCode_STRING),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{
					storetest.StrVal(ref.Workspace), storetest.StrVal("draining"), storetest.NullVal(),
				}}, nil)
			case strings.Contains(sql, "FROM tr_lease WHERE workspace_id = @w"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("lease_id", sppb.TypeCode_STRING),
					storetest.Field("consumed", sppb.TypeCode_INT64),
					storetest.Field("fault_usage", sppb.TypeCode_INT64),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{
					storetest.StrVal(leaseID), storetest.Int64Val(totalConsumed), storetest.Int64Val(0),
				}}, nil)
			case strings.Contains(sql, "FROM tr_lease_hold"):
				meta.RowType = &sppb.StructType{}
				return storetest.SendRows(stream, meta, nil, nil)
			case strings.Contains(sql, "FROM tr_lease_handoff"):
				meta.RowType = &sppb.StructType{}
				return storetest.SendRows(stream, meta, nil, nil)
			case strings.Contains(sql, "FROM tr_lease_drain"):
				// Return an undecided auth so CloseLease returns cleanly after readPacks succeeds.
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("authorization_id", sppb.TypeCode_STRING),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{storetest.StrVal(auth3)}}, nil)
			case strings.Contains(sql, "FROM tr_lease_donor"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("credit_shard", sppb.TypeCode_INT64),
					storetest.Field("allocation", sppb.TypeCode_INT64),
					storetest.Field("consumed", sppb.TypeCode_INT64),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{
					storetest.Int64Val(0), storetest.Int64Val(30), storetest.Int64Val(totalConsumed),
				}}, nil)
			case strings.Contains(sql, "FROM tr_lease_record"):
				meta.RowType = &sppb.StructType{}
				return storetest.SendRows(stream, meta, nil, nil)
			default:
				t.Fatalf("unexpected SQL: %s", sql)
				return nil
			}
		},
	})

	validBody := fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":5,"record_id":"o1"},{"a":%q,"kind":"refund","charge":0,"record_id":"o2"}]}`, auth1, auth2)
	dupSameLen := bytes.Replace(validBody, []byte(auth2), []byte(auth1), 1)
	if len(dupSameLen) != len(validBody) {
		t.Fatalf("length mismatch: %d vs %d", len(dupSameLen), len(validBody))
	}

	// Valid control succeeds across all four readPacks callers and CheckWinners.
	packs = []fakePack{{version: 1, body: validBody, count: 2}}
	totalConsumed = 5
	sawTags = nil
	if _, err := s.Load(ctx, ref); err != nil {
		t.Fatalf("Load control: %v", err)
	}
	if _, _, err := s.LoadWinners(ctx, ref); err != nil {
		t.Fatalf("LoadWinners control: %v", err)
	}
	if d, err := s.Disposition(ctx, auth1); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 5 {
		t.Fatalf("Disposition control: %+v %v", d, err)
	}
	if c, err := s.CloseLease(ctx, ref, 1, time.Now(), time.Now()); err != nil || c.Refused != RefusedUndecided {
		t.Fatalf("CloseLease control: %+v %v", c, err)
	}
	if probs, err := s.CheckWinners(ctx, ref.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("CheckWinners control: %v %v", probs, err)
	}
	if !strings.Contains(sawReadPacksSQL, "winner_count") || !strings.Contains(sawCheckWinnersSQL, "winner_count") {
		t.Fatalf("winner_count not projected: readPacks=%q checkWinners=%q", sawReadPacksSQL, sawCheckWinnersSQL)
	}
	wantTags := []string{"fastpath-load", "fastpath-load-winners", "fastpath-disposition", "fastpath-close"}
	if !slices.Equal(sawTags, wantTags) {
		t.Fatalf("readPacks tags = %v, want %v", sawTags, wantTags)
	}
	if sawAuditPriority != sppb.RequestOptions_PRIORITY_LOW {
		t.Fatalf("CheckWinners priority = %v, want LOW", sawAuditPriority)
	}

	// Corrupt packs fail all four readPacks callers. CheckWinners fails too,
	// except that an authorization decided twice is what it is there to report.
	corrupt := []struct {
		name  string
		body  []byte
		count int64
	}{
		{"winner_count 1 vs empty", []byte(`{"v":1,"winners":[]}`), 1},
		{"winner_count -1", []byte(`{"v":1,"winners":[]}`), -1},
		{"unsupported kind", fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"Settle","charge":0,"record_id":"o1"}]}`, auth1), 1},
		{"dup a same length", dupSameLen, 2},
		{"missing charge", fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"reap","record_id":"o1"}]}`, auth1), 1},
		{"dup work", fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"reap","charge":0,"record_id":"o1","work":{},"work":{}}]}`, auth1), 1},
		{"truncated framing", []byte(`{"v":1,"winners":[{"a":"x","work":{`), 1},
		{"raw ff in a", append([]byte(`{"v":1,"winners":[{"a":"bad`), append([]byte{0xff}, []byte(`","kind":"reap","charge":0,"record_id":"o1"}]}`)...)...), 1},
		{"raw ff in outer key", append([]byte(`{"v":1,"winners":[],"k`), append([]byte{0xff}, []byte(`":1}`)...)...), 0},
	}
	for _, tc := range corrupt {
		packs = []fakePack{{version: 1, body: tc.body, count: tc.count}}
		if _, err := s.Load(ctx, ref); err == nil {
			t.Errorf("%s: Load succeeded", tc.name)
		}
		if _, _, err := s.LoadWinners(ctx, ref); err == nil {
			t.Errorf("%s: LoadWinners succeeded", tc.name)
		}
		if _, err := s.Disposition(ctx, auth1); err == nil {
			t.Errorf("%s: Disposition succeeded", tc.name)
		}
		if _, err := s.CloseLease(ctx, ref, 1, time.Now(), time.Now()); err == nil {
			t.Errorf("%s: CloseLease succeeded", tc.name)
		}
		probs, err := s.CheckWinners(ctx, ref.Workspace)
		if strings.HasPrefix(tc.name, "dup a ") {
			if err != nil || len(probs) == 0 || !strings.Contains(probs[0], "twice") {
				t.Errorf("%s: CheckWinners = %v %v, want the duplicate reported", tc.name, probs, err)
			}
		} else if err == nil {
			t.Errorf("%s: CheckWinners succeeded", tc.name)
		}
	}

	// Cross-pack duplicate a is still reported as a CheckWinners problem, not a decode error.
	one := fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":5,"record_id":"o1"}]}`, auth1)
	packs = []fakePack{{version: 1, body: one, count: 1}, {version: 2, body: one, count: 1}}
	totalConsumed = 10
	if probs, err := s.CheckWinners(ctx, ref.Workspace); err != nil || len(probs) != 1 {
		t.Fatalf("cross-pack duplicate: probs=%v err=%v, want 1 problem", probs, err)
	}

	// Malformed optional work stays isolated to that winner's Disposition.
	rawFF := append([]byte(`{"v":1,"est":10,"digest":"`+b64(testDigest32("w"))+`","snap":1,"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":0,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},"endpoint":"bad`), 0xff)
	rawFF = append(rawFF, []byte(`"}`)...)
	badWorks := map[string][]byte{
		"raw_ff":    rawFF,
		"surrogate": []byte(`{"v":1,"est":10,"digest":"` + b64(testDigest32("w")) + `","snap":1,"counts":{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":0,"output_tokens":0,"price_tier_input_tokens":0,"reasoning_tokens":0},"endpoint":"bad\uD800"}`),
		"bad_count": []byte(`{"v":1,"est":10,"digest":"` + b64(testDigest32("w")) + `","snap":1,"counts":"bad","endpoint":"ep"}`),
		"null_work": []byte(`null`),
	}
	p2 := fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":2,"record_id":"o5"}]}`, auth3)
	for name, bw := range badWorks {
		var p1 bytes.Buffer
		fmt.Fprintf(&p1, `{"v":1,"winners":[{"a":%q,"kind":"reap","charge":3,"record_id":"o2","work":`, auth1)
		p1.Write(bw)
		fmt.Fprintf(&p1, `},{"a":%q,"kind":"settle","charge":4,"record_id":"o3"}]}`, auth2)
		packs = []fakePack{{version: 1, body: p1.Bytes(), count: 2}, {version: 2, body: p2, count: 1}}
		totalConsumed = 9
		gotPacks, _, err := s.LoadWinners(ctx, ref)
		if err != nil || len(gotPacks) != 2 || !bytes.Equal(gotPacks[0].Winners[0].Work, bw) {
			t.Fatalf("%s: LoadWinners=%+v err=%v", name, gotPacks, err)
		}
		if probs, err := s.CheckWinners(ctx, ref.Workspace); err != nil || len(probs) != 0 {
			t.Fatalf("%s: CheckWinners=%v err=%v", name, probs, err)
		}
		if d, err := s.Disposition(ctx, auth1); err == nil {
			t.Fatalf("%s: malformed reap Disposition succeeded: %+v", name, d)
		}
		if d, err := s.Disposition(ctx, auth2); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 4 {
			t.Fatalf("%s: sibling winner Disposition=%+v err=%v", name, d, err)
		}
		if d, err := s.Disposition(ctx, auth3); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 2 {
			t.Fatalf("%s: later pack winner Disposition=%+v err=%v", name, d, err)
		}
	}
}

func TestParseWinnerReapSnapshot(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	leaseID := NewLeaseID()
	ref := LeaseRef{Workspace: "ws-w", LeaseID: leaseID}
	auth, _ := NewAuthorizationID(leaseID)
	digest := testDigest32("reap-body")
	counts := testSampleCounts()
	zeroCounts := record.Counts{}

	type drainStub struct {
		present  bool
		rpcErr   error
		kind     string
		charge   int64
		estimate int64
		raise    int64
		digest   []byte
		money    []byte
		seq      spanner.NullInt64
		cause    string
	}
	var stub drainStub
	var sawKey []string
	var sawTag string
	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead: func(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
			if req.GetTable() != "tr_lease_drain" {
				t.Fatalf("unexpected read table %q", req.GetTable())
			}
			sawTag = req.GetRequestOptions().GetRequestTag()
			sawKey = nil
			for _, v := range req.GetKeySet().GetKeys()[0].GetValues() {
				sawKey = append(sawKey, v.GetStringValue())
			}
			if stub.rpcErr != nil {
				return stub.rpcErr
			}
			fields := []*sppb.StructType_Field{
				storetest.Field("kind", sppb.TypeCode_STRING),
				storetest.Field("charge", sppb.TypeCode_INT64),
				storetest.Field("estimate", sppb.TypeCode_INT64),
				storetest.Field("door_raise", sppb.TypeCode_INT64),
				storetest.Field("record_digest", sppb.TypeCode_BYTES),
				storetest.Field("money", sppb.TypeCode_BYTES),
				storetest.Field("snapshot_owner_seq", sppb.TypeCode_INT64),
				storetest.Field("cause", sppb.TypeCode_STRING),
			}
			var rows [][]*structpb.Value
			if stub.present {
				rows = append(rows, []*structpb.Value{
					storetest.StrVal(stub.kind), storetest.Int64Val(stub.charge), storetest.Int64Val(stub.estimate),
					storetest.Int64Val(stub.raise), nullBytesVal(stub.digest), storetest.BytesVal(stub.money),
					nullInt64Val(stub.seq), storetest.StrVal(stub.cause),
				})
			}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), fields), rows, nil)
		},
	})
	ro := client.ReadOnlyTransaction()
	defer ro.Close()

	// Empty Work is undecided, never zero.
	for _, work := range []json.RawMessage{nil, {}} {
		seq, snap, err := parseWinnerReapSnapshot(ctx, ro, ref, Winner{AuthorizationID: auth, Kind: "reap", Charge: 0, RecordID: "o2", Work: work})
		if err != nil || seq.Valid || snap != nil {
			t.Fatalf("empty work: seq=%+v snap=%+v err=%v", seq, snap, err)
		}
	}

	// Owner winner valid cases (including charge > est from stream ceiling and zero-cost all-zero counts).
	ownerWork := func(extra map[string]any) json.RawMessage {
		m := map[string]any{"v": 1, "est": 10, "digest": b64(digest), "snap": 2}
		maps.Copy(m, extra)
		return marshalTestJSON(t, m)
	}
	fake.Reset()
	seq, snap, err := parseWinnerReapSnapshot(ctx, ro, ref, Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 25, RecordID: "o5",
		Work: ownerWork(map[string]any{"counts": counts, "endpoint": "ep-1", "future": "ok"}),
	})
	if err != nil || seq != (spanner.NullInt64{Int64: 2, Valid: true}) || snap == nil ||
		snap.Counts != counts || snap.Endpoint != "ep-1" || snap.Charge != 25 || len(fake.Reads()) != 0 {
		t.Fatalf("owner full winner: seq=%+v snap=%+v err=%v reads=%d", seq, snap, err, len(fake.Reads()))
	}
	seq, snap, err = parseWinnerReapSnapshot(ctx, ro, ref, Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 0, RecordID: "o3",
		Work: ownerWork(map[string]any{"counts": zeroCounts, "endpoint": "ep-0"}),
	})
	if err != nil || seq.Int64 != 2 || snap == nil || snap.Counts != zeroCounts || snap.Charge != 0 {
		t.Fatalf("owner zero-cost winner: seq=%+v snap=%+v err=%v", seq, snap, err)
	}
	seq, snap, err = parseWinnerReapSnapshot(ctx, ro, ref, Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 7, RecordID: "o3", Work: ownerWork(nil),
	})
	if err != nil || seq != (spanner.NullInt64{Int64: 2, Valid: true}) || snap != nil {
		t.Fatalf("owner legacy winner: seq=%+v snap=%+v err=%v", seq, snap, err)
	}

	// Drain winner with snap >= 1 never reads tr_lease_drain.
	moneyCeil := []byte(`{"charge":15,"est":10,"ceil":20}`)
	drainWork := func(money []byte, extra map[string]any) json.RawMessage {
		m := map[string]any{"v": 1, "est": 10, "digest": b64(digest), "cause": "reap", "money": b64(money)}
		maps.Copy(m, extra)
		return marshalTestJSON(t, m)
	}
	fake.Reset()
	seq, snap, err = parseWinnerReapSnapshot(ctx, ro, ref, Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 15, FromDrain: true, RecordID: "reap-" + auth,
		Work: drainWork(moneyCeil, map[string]any{"snap": 4, "counts": counts, "endpoint": "ep-d"}),
	})
	if err != nil || seq != (spanner.NullInt64{Int64: 4, Valid: true}) || snap == nil ||
		snap.Charge != 15 || snap.Endpoint != "ep-d" || len(fake.Reads()) != 0 {
		t.Fatalf("drain full winner: seq=%+v snap=%+v err=%v reads=%d", seq, snap, err, len(fake.Reads()))
	}
	moneyZero := []byte(`{"charge":0,"est":10}`)
	seq, snap, err = parseWinnerReapSnapshot(ctx, ro, ref, Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 0, FromDrain: true, RecordID: "reap-" + auth,
		Work: drainWork(moneyZero, map[string]any{"snap": 1}),
	})
	if err != nil || seq != (spanner.NullInt64{Int64: 1, Valid: true}) || snap != nil || len(fake.Reads()) != 0 {
		t.Fatalf("drain legacy zero-cost winner: seq=%+v snap=%+v err=%v reads=%d", seq, snap, err, len(fake.Reads()))
	}

	// Owner and drain winner rejections (no tr_lease_drain read needed).
	rawFFEp := append([]byte(`{"v":1,"est":10,"digest":"`+b64(digest)+`","snap":1,"counts":`+string(marshalTestJSON(t, zeroCounts))+`,"endpoint":"a`), 0xff)
	rawFFEp = append(rawFFEp, []byte(`"}`)...)
	badWinners := []struct {
		name string
		w    Winner
	}{
		{"negative charge", Winner{AuthorizationID: auth, Kind: "reap", Charge: -1, RecordID: "o5", Work: ownerWork(nil)}},
		{"empty object", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{}`)}},
		{"null work", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`null`)}},
		{"array work", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`[]`)}},
		{"snap null only", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{"snap":null}`)}},
		{"gseq usage charge", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{"gseq":2,"usage":"e30=","charge":0}`)}},
		{"bom", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: append([]byte{0xef, 0xbb, 0xbf}, ownerWork(nil)...)}},
		{"trailing", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: append(ownerWork(nil), []byte(" {}")...)}},
		{"dup key", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{"v":1,"v":1,"est":10,"digest":"` + b64(digest) + `","snap":1}`)}},
		{"raw ff endpoint", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: rawFFEp}},
		{"surrogate endpoint", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{"v":1,"est":10,"digest":"` + b64(digest) + `","snap":1,"counts":` + string(marshalTestJSON(t, zeroCounts)) + `,"endpoint":"a\uD800"}`)}},
		{"owner absent snap", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: []byte(`{"v":1,"est":10,"digest":"` + b64(digest) + `"}`)}},
		{"owner zero snap", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"snap": 0})}},
		{"owner null snap", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"snap": nil})}},
		{"owner snap == seq", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o2", Work: ownerWork(map[string]any{"snap": 2})}},
		{"owner snap > seq", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o2", Work: ownerWork(map[string]any{"snap": 3})}},
		{"owner id empty", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "", Work: ownerWork(nil)}},
		{"owner id o", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o", Work: ownerWork(nil)}},
		{"owner id o0", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o0", Work: ownerWork(nil)}},
		{"owner id o05", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o05", Work: ownerWork(nil)}},
		{"owner id o+5", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o+5", Work: ownerWork(nil)}},
		{"owner id o-1", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o-1", Work: ownerWork(nil)}},
		{"owner id o space 5", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o 5", Work: ownerWork(nil)}},
		{"owner id o5 space", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5 ", Work: ownerWork(nil)}},
		{"owner id o tab 5", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o\t5", Work: ownerWork(nil)}},
		{"owner id overflow", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o9223372036854775808", Work: ownerWork(nil)}},
		{"owner id x5", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "x5", Work: ownerWork(nil)}},
		{"owner id reap-", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "reap-" + auth, Work: ownerWork(nil)}},
		{"owner with money", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"money": b64(moneyZero)})}},
		{"owner with cause", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"cause": "reap"})}},
		{"owner v 2", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"v": 2})}},
		{"owner short digest", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"digest": b64([]byte("short"))})}},
		{"owner bad b64 digest", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"digest": "!!!"})}},
		{"owner counts only", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"counts": counts})}},
		{"owner endpoint only", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"endpoint": "ep"})}},
		{"owner null boot", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"boot": nil})}},
		{"owner case Gseq", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"Gseq": 1})}},
		{"owner fold snap", Winner{AuthorizationID: auth, Kind: "reap", RecordID: "o5", Work: ownerWork(map[string]any{"\u017fnap": 1})}},
		{"drain bad id", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "o2", Work: drainWork(moneyZero, map[string]any{"snap": 1})}},
		{"drain bad cause", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"snap": 1, "cause": "other"})}},
		{"drain with boot", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"snap": 1, "boot": b64([]byte("b"))})}},
		{"drain bad money b64", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: marshalTestJSON(t, map[string]any{"v": 1, "est": 10, "digest": b64(digest), "cause": "reap", "money": "!!!", "snap": 1})}},
		{"drain money extra key", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":0,"est":10,"x":1}`), map[string]any{"snap": 1})}},
		{"drain money missing est", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":0}`), map[string]any{"snap": 1})}},
		{"drain money ceil <= est", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":0,"est":10,"ceil":10}`), map[string]any{"snap": 1})}},
		{"drain money charge mismatch", Winner{AuthorizationID: auth, Kind: "reap", Charge: 1, FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"snap": 1})}},
		{"drain money est mismatch", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":0,"est":11}`), map[string]any{"snap": 1})}},
		{"drain money over bound", Winner{AuthorizationID: auth, Kind: "reap", Charge: 11, FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":11,"est":10}`), map[string]any{"snap": 1})}},
		{"drain money -0", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":-0,"est":10}`), map[string]any{"snap": 1})}},
		{"drain explicit zero snap", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"snap": 0})}},
		{"drain zero nonzero charge", Winner{AuthorizationID: auth, Kind: "reap", Charge: 1, FromDrain: true, RecordID: "reap-" + auth, Work: drainWork([]byte(`{"charge":1,"est":10}`), nil)}},
		{"drain zero with counts", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"counts": zeroCounts, "endpoint": "ep"})}},
		{"drain zero with gseq", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"gseq": 1})}},
		{"drain zero with usage", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"usage": "e30="})}},
		{"drain zero with hash", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"hash": b64(digest)})}},
		{"drain zero with basis", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"basis": b64([]byte("b"))})}},
		{"drain zero with Usage alias", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"Usage": "e30="})}},
		{"drain zero with null gseq", Winner{AuthorizationID: auth, Kind: "reap", FromDrain: true, RecordID: "reap-" + auth, Work: drainWork(moneyZero, map[string]any{"gseq": nil})}},
	}
	for _, tc := range badWinners {
		fake.Reset()
		if seq, snap, err := parseWinnerReapSnapshot(ctx, ro, ref, tc.w); err == nil {
			t.Errorf("%s: accepted seq=%+v snap=%+v", tc.name, seq, snap)
		}
		if len(fake.Reads()) != 0 {
			t.Errorf("%s: unexpected drain read before rejection", tc.name)
		}
	}

	// Zero-reap drain winner PK confirmation.
	baseStub := drainStub{
		present: true, kind: "reap", charge: 0, estimate: 10, raise: 0,
		digest: digest, money: moneyZero, seq: spanner.NullInt64{Int64: 0, Valid: true}, cause: "reap",
	}
	zeroDrainWinner := Winner{
		AuthorizationID: auth, Kind: "reap", Charge: 0, FromDrain: true, RecordID: "reap-" + auth,
		Work: drainWork(moneyZero, nil),
	}
	fake.Reset()
	stub = baseStub
	seq, snap, err = parseWinnerReapSnapshot(ctx, ro, ref, zeroDrainWinner)
	if err != nil || seq != (spanner.NullInt64{Int64: 0, Valid: true}) || snap != nil {
		t.Fatalf("valid zero-reap drain winner: seq=%+v snap=%+v err=%v", seq, snap, err)
	}
	if len(fake.Reads()) != 1 || sawTag != "fastpath-disposition" ||
		!slices.Equal(sawKey, []string{ref.Workspace, ref.LeaseID, auth, "reap-" + auth}) {
		t.Fatalf("drain PK read: reads=%d tag=%q key=%v", len(fake.Reads()), sawTag, sawKey)
	}

	mutStub := func(fn func(*drainStub)) drainStub {
		c := baseStub
		fn(&c)
		return c
	}
	for name, st := range map[string]drainStub{
		"missing row":     mutStub(func(s *drainStub) { s.present = false }),
		"rpc error":       mutStub(func(s *drainStub) { s.rpcErr = status.Error(codes.PermissionDenied, "denied") }),
		"non-row missing": mutStub(func(s *drainStub) { s.rpcErr = status.Error(codes.NotFound, "Table not found") }),
		"null seq":        mutStub(func(s *drainStub) { s.seq = spanner.NullInt64{} }),
		"seq 1":           mutStub(func(s *drainStub) { s.seq = spanner.NullInt64{Int64: 1, Valid: true} }),
		"seq -1":          mutStub(func(s *drainStub) { s.seq = spanner.NullInt64{Int64: -1, Valid: true} }),
		"door_raise 1":    mutStub(func(s *drainStub) { s.raise = 1 }),
		"kind settle":     mutStub(func(s *drainStub) { s.kind = "settle" }),
		"cause other":     mutStub(func(s *drainStub) { s.cause = "other" }),
		"charge 1":        mutStub(func(s *drainStub) { s.charge = 1 }),
		"estimate 11":     mutStub(func(s *drainStub) { s.estimate = 11 }),
		"digest mismatch": mutStub(func(s *drainStub) { s.digest = testDigest32("other") }),
		"digest null":     mutStub(func(s *drainStub) { s.digest = nil }),
		"money mismatch":  mutStub(func(s *drainStub) { s.money = []byte(`{"charge":0,"est":10,"ceil":20}`) }),
	} {
		stub = st
		if seq, snap, err := parseWinnerReapSnapshot(ctx, ro, ref, zeroDrainWinner); err == nil {
			t.Errorf("drain stub %q accepted: seq=%+v snap=%+v", name, seq, snap)
		}
	}
}

func TestParseRecordReapSnapshotAndDispositionFallback(t *testing.T) {
	leaseID := NewLeaseID()
	otherLease := NewLeaseID()
	auth, _ := NewAuthorizationID(leaseID)
	otherAuth, _ := NewAuthorizationID(otherLease)
	hash32 := testDigest32("h")
	counts := testSampleCounts()
	zeroCounts := record.Counts{}
	ts := "2026-10-08T12:34:56.789Z"
	ref := LeaseRef{Workspace: "ws-rec", LeaseID: leaseID}
	closedLease := &Lease{Ref: ref, State: "closed", CloseKind: spanner.NullString{StringVal: "auditor", Valid: true}}

	dueBody := func(extra map[string]any, drop ...string) []byte {
		m := map[string]any{
			"lease": leaseID, "a": auth, "est": 10, "charge": 4,
			"deadline": ts, "gseq": 1, "hash": b64(hash32), "usage": 100,
			"snap": 2, "basis": b64([]byte("basis")), "boot": b64([]byte("boot")),
		}
		for _, k := range drop {
			delete(m, k)
		}
		maps.Copy(m, extra)
		return marshalTestJSON(t, m)
	}
	reapRecBody := func(extra map[string]any, drop ...string) []byte {
		m := map[string]any{
			"v": 1, "lease": leaseID, "a": auth, "est": 10, "charge": 0, "at": ts,
		}
		for _, k := range drop {
			delete(m, k)
		}
		maps.Copy(m, extra)
		return marshalTestJSON(t, m)
	}
	digestOf := func(b []byte) []byte {
		s := sha256.Sum256(b)
		return s[:]
	}

	// Valid dueReap (full, legacy, zero-cost, ceil) on both generation and activity.
	for _, kind := range []string{"generation", "activity"} {
		b := dueBody(map[string]any{"counts": counts, "endpoint": "ep-due", "ceil": 20, "charge": 15})
		seq, snap, err := parseRecordReapSnapshot(auth, nil, kind, leaseID, digestOf(b), b, spanner.NullInt64{Int64: 15, Valid: true})
		if err != nil || seq != (spanner.NullInt64{Int64: 2, Valid: true}) || snap == nil ||
			snap.Counts != counts || snap.Endpoint != "ep-due" || snap.Charge != 15 {
			t.Fatalf("dueReap %s: seq=%+v snap=%+v err=%v", kind, seq, snap, err)
		}
	}
	bDueLegacy := dueBody(nil)
	if seq, snap, err := parseRecordReapSnapshot(auth, closedLease, "generation", leaseID, digestOf(bDueLegacy), bDueLegacy, spanner.NullInt64{Int64: 4, Valid: true}); err != nil || seq.Int64 != 2 || snap != nil {
		t.Fatalf("dueReap legacy: seq=%+v snap=%+v err=%v", seq, snap, err)
	}
	bDueZero := dueBody(map[string]any{"charge": 0, "counts": zeroCounts, "endpoint": "ep-z"})
	if seq, snap, err := parseRecordReapSnapshot(auth, nil, "generation", leaseID, digestOf(bDueZero), bDueZero, spanner.NullInt64{Int64: 0, Valid: true}); err != nil || seq.Int64 != 2 || snap == nil || snap.Counts != zeroCounts || snap.Charge != 0 {
		t.Fatalf("dueReap zero-cost: seq=%+v snap=%+v err=%v", seq, snap, err)
	}

	// Valid reapRecord (full, legacy including non-lease auth when lease==nil, zero reap with/without boot).
	bRecFull := reapRecBody(map[string]any{"charge": 6, "snap": 3, "gseq": 1, "usage": b64([]byte(`{"tokens":5}`)), "counts": counts, "endpoint": "ep-r", "boot": b64([]byte("b"))})
	if seq, snap, err := parseRecordReapSnapshot(auth, nil, "generation", leaseID, digestOf(bRecFull), bRecFull, spanner.NullInt64{Int64: 6, Valid: true}); err != nil || seq.Int64 != 3 || snap == nil || snap.Charge != 6 {
		t.Fatalf("reapRecord full: seq=%+v snap=%+v err=%v", seq, snap, err)
	}
	bRecLegacyAuth := reapRecBody(map[string]any{"a": "gwa-legacy-id", "snap": 3})
	if seq, snap, err := parseRecordReapSnapshot("gwa-legacy-id", nil, "activity", leaseID, digestOf(bRecLegacyAuth), bRecLegacyAuth, spanner.NullInt64{Int64: 0, Valid: true}); err != nil || seq.Int64 != 3 || snap != nil {
		t.Fatalf("reapRecord legacy auth: seq=%+v snap=%+v err=%v", seq, snap, err)
	}
	for _, extra := range []map[string]any{nil, {"boot": b64([]byte("boot"))}} {
		bz := reapRecBody(extra)
		if seq, snap, err := parseRecordReapSnapshot(auth, nil, "generation", leaseID, digestOf(bz), bz, spanner.NullInt64{Int64: 0, Valid: true}); err != nil || seq != (spanner.NullInt64{Int64: 0, Valid: true}) || snap != nil {
			t.Fatalf("reapRecord zero (%v): seq=%+v snap=%+v err=%v", extra, seq, snap, err)
		}
	}

	// Rejections on parseRecordReapSnapshot.
	bZeroValid := reapRecBody(nil)
	bOtherAuth := reapRecBody(map[string]any{"a": otherAuth})
	type recCase struct {
		name   string
		auth   string
		lease  *Lease
		kind   string
		rowLID string
		digest []byte
		body   []byte
		cost   spanner.NullInt64
	}
	badRec := []recCase{
		{"kind disposition", auth, closedLease, "disposition", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"kind empty", auth, nil, "", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"kind other", auth, nil, "other", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"empty body", auth, nil, "generation", leaseID, digestOf(bZeroValid), nil, spanner.NullInt64{Int64: 0, Valid: true}},
		{"null cost", auth, nil, "generation", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{}},
		{"neg cost", auth, nil, "generation", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: -1, Valid: true}},
		{"invalid row lease", auth, nil, "generation", "bad lease", digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"short digest", auth, nil, "generation", leaseID, []byte("short"), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"digest mismatch", auth, nil, "generation", leaseID, testDigest32("wrong"), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"row lease != lease arg", auth, &Lease{Ref: LeaseRef{Workspace: "w", LeaseID: otherLease}}, "generation", leaseID, digestOf(bZeroValid), bZeroValid, spanner.NullInt64{Int64: 0, Valid: true}},
		{"encoded lease != row lease", otherAuth, nil, "generation", leaseID, digestOf(bOtherAuth), bOtherAuth, spanner.NullInt64{Int64: 0, Valid: true}},
	}
	addBodyBad := func(name string, a string, b []byte, cost int64) {
		badRec = append(badRec, recCase{name, a, nil, "generation", leaseID, digestOf(b), b, spanner.NullInt64{Int64: cost, Valid: true}})
	}
	addBodyBad("empty object", auth, []byte(`{}`), 0)
	addBodyBad("null body", auth, []byte(`null`), 0)
	addBodyBad("bom", auth, append([]byte{0xef, 0xbb, 0xbf}, bZeroValid...), 0)
	addBodyBad("dup key", auth, []byte(`{"v":1,"v":1,"lease":"`+leaseID+`","a":"`+auth+`","est":10,"charge":0,"at":"`+ts+`"}`), 0)
	addBodyBad("due missing snap", auth, dueBody(nil, "snap"), 4)
	addBodyBad("due zero snap", auth, dueBody(map[string]any{"snap": 0}), 4)
	addBodyBad("due null snap", auth, dueBody(map[string]any{"snap": nil}), 4)
	addBodyBad("due usage string", auth, dueBody(map[string]any{"usage": "e30="}), 4)
	addBodyBad("due missing usage", auth, dueBody(nil, "usage"), 4)
	addBodyBad("due bad deadline", auth, dueBody(map[string]any{"deadline": "nope"}), 4)
	addBodyBad("due zero deadline", auth, dueBody(map[string]any{"deadline": "0001-01-01T00:00:00Z"}), 4)
	addBodyBad("due gseq 0", auth, dueBody(map[string]any{"gseq": 0}), 4)
	addBodyBad("due missing gseq", auth, dueBody(nil, "gseq"), 4)
	addBodyBad("due short hash", auth, dueBody(map[string]any{"hash": b64([]byte("x"))}), 4)
	addBodyBad("due empty basis", auth, dueBody(map[string]any{"basis": ""}), 4)
	addBodyBad("due empty boot", auth, dueBody(map[string]any{"boot": ""}), 4)
	addBodyBad("due with v", auth, dueBody(map[string]any{"v": 1}), 4)
	addBodyBad("due with at", auth, dueBody(map[string]any{"at": ts}), 4)
	addBodyBad("due body auth mismatch", auth, dueBody(map[string]any{"a": otherAuth}), 4)
	addBodyBad("due body lease mismatch", auth, dueBody(map[string]any{"lease": otherLease}), 4)
	addBodyBad("due charge != cost", auth, dueBody(map[string]any{"charge": 4}), 5)
	addBodyBad("due ceil <= est", auth, dueBody(map[string]any{"ceil": 10}), 4)
	addBodyBad("due charge > bound", auth, dueBody(map[string]any{"charge": 11}), 11)
	addBodyBad("due counts only", auth, dueBody(map[string]any{"counts": counts}), 4)
	addBodyBad("due case Gseq", auth, dueBody(map[string]any{"Gseq": 2}), 4)
	addBodyBad("due surrogate endpoint", auth, []byte(`{"lease":"`+leaseID+`","a":"`+auth+`","est":10,"charge":4,"deadline":"`+ts+`","gseq":1,"hash":"`+b64(hash32)+`","usage":1,"snap":2,"basis":"`+b64([]byte("b"))+`","boot":"`+b64([]byte("b"))+`","counts":`+string(marshalTestJSON(t, zeroCounts))+`,"endpoint":"a\uD800"}`), 4)
	addBodyBad("rec v 2", auth, reapRecBody(map[string]any{"v": 2}), 0)
	addBodyBad("rec missing v", auth, reapRecBody(nil, "v"), 0)
	addBodyBad("rec bad at", auth, reapRecBody(map[string]any{"at": "bad"}), 0)
	addBodyBad("rec zero at", auth, reapRecBody(map[string]any{"at": "0001-01-01T00:00:00Z"}), 0)
	addBodyBad("rec with deadline", auth, reapRecBody(map[string]any{"deadline": ts}), 0)
	addBodyBad("rec usage int", auth, reapRecBody(map[string]any{"snap": 1, "usage": 10}), 0)
	addBodyBad("rec null gseq", auth, reapRecBody(map[string]any{"snap": 1, "gseq": nil}), 0)
	addBodyBad("rec null usage", auth, reapRecBody(map[string]any{"snap": 1, "usage": nil}), 0)
	addBodyBad("rec bad boot b64", auth, reapRecBody(map[string]any{"snap": 1, "boot": "!!!"}), 0)
	addBodyBad("rec explicit zero snap", auth, reapRecBody(map[string]any{"snap": 0}), 0)
	addBodyBad("rec zero non-lease auth", "gwa-legacy-id", reapRecBody(map[string]any{"a": "gwa-legacy-id"}), 0)
	addBodyBad("rec zero nonzero charge", auth, reapRecBody(map[string]any{"charge": 1}), 1)
	addBodyBad("rec zero with gseq", auth, reapRecBody(map[string]any{"gseq": 1}), 0)
	addBodyBad("rec zero with hash", auth, reapRecBody(map[string]any{"hash": b64(hash32)}), 0)
	addBodyBad("rec zero with usage", auth, reapRecBody(map[string]any{"usage": b64([]byte(`{"tokens":0}`))}), 0)
	addBodyBad("rec zero with basis", auth, reapRecBody(map[string]any{"basis": b64([]byte("b"))}), 0)
	addBodyBad("rec zero with counts", auth, reapRecBody(map[string]any{"counts": zeroCounts, "endpoint": "ep"}), 0)
	addBodyBad("rec zero with Usage alias", auth, reapRecBody(map[string]any{"Usage": "e30="}), 0)
	addBodyBad("rec zero with null gseq", auth, reapRecBody(map[string]any{"gseq": nil}), 0)
	for _, tc := range badRec {
		if seq, snap, err := parseRecordReapSnapshot(tc.auth, tc.lease, tc.kind, tc.rowLID, tc.digest, tc.body, tc.cost); err == nil {
			t.Errorf("parseRecordReapSnapshot accepted %q: seq=%+v snap=%+v", tc.name, seq, snap)
		}
	}

	// Full Store.Disposition via FakeSpanner: incompatible kind never falls through to closed-lease release.
	ctx, cancel := context.WithTimeout(context.Background(), guard)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	var leasePresent bool
	var recKind, recOutcome string
	var recDigest, recBody []byte
	var sawRecSQL, sawRecTag string
	fake.SetHandlers(storetest.FakeHandlers{
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			sql := req.GetSql()
			meta := fake.BeginMetadata(req.GetTransaction(), nil)
			switch {
			case strings.Contains(sql, "FROM tr_lease@{FORCE_INDEX=tr_lease_by_id}"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("workspace_id", sppb.TypeCode_STRING),
					storetest.Field("state", sppb.TypeCode_STRING),
					storetest.Field("close_kind", sppb.TypeCode_STRING),
				}}
				var rows [][]*structpb.Value
				if leasePresent {
					rows = append(rows, []*structpb.Value{
						storetest.StrVal(ref.Workspace), storetest.StrVal("closed"), storetest.StrVal("auditor"),
					})
				}
				return storetest.SendRows(stream, meta, rows, nil)
			case strings.Contains(sql, "FROM tr_lease_winners"):
				meta.RowType = &sppb.StructType{}
				return storetest.SendRows(stream, meta, nil, nil)
			case strings.Contains(sql, "FROM tr_lease_record"):
				sawRecSQL = sql
				sawRecTag = req.GetRequestOptions().GetRequestTag()
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("kind", sppb.TypeCode_STRING),
					storetest.Field("lease_id", sppb.TypeCode_STRING),
					storetest.Field("outcome", sppb.TypeCode_STRING),
					storetest.Field("cost", sppb.TypeCode_INT64),
					storetest.Field("winner_digest", sppb.TypeCode_BYTES),
					storetest.Field("body", sppb.TypeCode_BYTES),
				}}
				var bodyVal *structpb.Value = storetest.NullVal()
				if recOutcome == "reaped_snapshot" {
					bodyVal = nullBytesVal(recBody)
				}
				rows := [][]*structpb.Value{{
					storetest.StrVal(recKind), storetest.StrVal(leaseID), storetest.StrVal(recOutcome),
					storetest.Int64Val(0), nullBytesVal(recDigest), bodyVal,
				}}
				return storetest.SendRows(stream, meta, rows, nil)
			default:
				t.Fatalf("unexpected SQL: %s", sql)
				return nil
			}
		},
	})

	for _, present := range []bool{false, true} {
		leasePresent = present
		recKind, recOutcome, recDigest, recBody = "disposition", "reaped_snapshot", digestOf(bZeroValid), bZeroValid
		if d, err := s.Disposition(ctx, auth); err == nil {
			t.Fatalf("leasePresent=%v: disposition kind fell through: %+v", present, d)
		}
		// Control: same body with kind=generation succeeds as zero reap.
		recKind = "generation"
		if d, err := s.Disposition(ctx, auth); err != nil || d.Outcome != "reaped_snapshot" || d.From != "record" ||
			!d.SnapshotSeq.Valid || d.SnapshotSeq.Int64 != 0 || d.Snapshot != nil {
			t.Fatalf("leasePresent=%v: generation zero reap control: %+v %v", present, d, err)
		}
	}
	// Bad digest on retained closed lease also fails without falling through to released.
	leasePresent = true
	recKind, recOutcome, recDigest, recBody = "generation", "reaped_snapshot", testDigest32("bad"), bZeroValid
	if d, err := s.Disposition(ctx, auth); err == nil {
		t.Fatalf("bad digest fell through: %+v", d)
	}
	// Non-reap settled row succeeds even with malformed body.
	recKind, recOutcome, recDigest, recBody = "generation", "settled", nil, []byte("not-json")
	if d, err := s.Disposition(ctx, auth); err != nil || d.Outcome != "settled" || d.From != "record" {
		t.Fatalf("settled malformed body: %+v %v", d, err)
	}
	norm := strings.Join(strings.Fields(sawRecSQL), " ")
	for _, want := range []string{
		"SELECT kind, lease_id, outcome, cost, winner_digest, IF(outcome = 'reaped_snapshot', body, NULL) FROM tr_lease_record",
		"ORDER BY CASE kind WHEN 'generation' THEN 0 WHEN 'disposition' THEN 1 ELSE 2 END LIMIT 1",
	} {
		if !strings.Contains(norm, want) {
			t.Fatalf("record SQL missing %q: %s", want, norm)
		}
	}
	if sawRecTag != "fastpath-disposition" {
		t.Fatalf("record query tag = %q, want fastpath-disposition", sawRecTag)
	}
}

func TestDispositionAndPackStrictEmulator(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	counts := testSampleCounts()
	zeroCounts := record.Counts{}
	hash32 := testDigest32("em-h")
	ts := "2026-10-08T12:00:00Z"

	// 1. Corrupt pack in tr_lease_winners fails Load, LoadWinners, Disposition, CloseLease;
	// CheckWinners fails or, for an authorization decided twice, reports it.
	badPacks := []struct {
		name  string
		makeP func(a1, a2 string) ([]byte, int64)
	}{
		{"winner_count mismatch", func(string, string) ([]byte, int64) { return []byte(`{"v":1,"winners":[]}`), 1 }},
		{"unsupported kind", func(a1, _ string) ([]byte, int64) {
			return fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"Settle","charge":0,"record_id":"o1"}]}`, a1), 1
		}},
		{"dup a same length", func(a1, _ string) ([]byte, int64) {
			return fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":0,"record_id":"o1"},{"a":%q,"kind":"refund","charge":0,"record_id":"o2"}]}`, a1, a1), 2
		}},
	}
	for _, tc := range badPacks {
		ref := wonLease(t, s)
		a1, _ := NewAuthorizationID(ref.LeaseID)
		a2, _ := NewAuthorizationID(ref.LeaseID)
		execLease(t, ref, `UPDATE tr_lease SET state = 'draining', drained_by = 'owner',
			fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND), boundary_seq = 1,
			boundary_publish_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND), holds_listed_seq = 1
			WHERE workspace_id = @w AND lease_id = @l`)
		body, cnt := tc.makeP(a1, a2)
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			p := ref.params()
			p["body"], p["cnt"] = body, cnt
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_lease_winners SET pack = @body, winner_count = @cnt WHERE workspace_id = @w AND lease_id = @l AND commit_version = 1`,
				Params: p,
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := s.Load(ctx, ref); err == nil {
			t.Errorf("%s: Load succeeded", tc.name)
		}
		if _, _, err := s.LoadWinners(ctx, ref); err == nil {
			t.Errorf("%s: LoadWinners succeeded", tc.name)
		}
		if _, err := s.Disposition(ctx, a1); err == nil {
			t.Errorf("%s: Disposition succeeded", tc.name)
		}
		if _, err := s.CloseLease(ctx, ref, 1, time.Now(), time.Now()); err == nil {
			t.Errorf("%s: CloseLease succeeded", tc.name)
		}
		probs, err := s.CheckWinners(ctx, ref.Workspace)
		if strings.HasPrefix(tc.name, "dup a ") {
			if err != nil || len(probs) == 0 || !strings.Contains(probs[0], "twice") {
				t.Errorf("%s: CheckWinners = %v %v, want the duplicate reported", tc.name, probs, err)
			}
		} else if err == nil {
			t.Errorf("%s: CheckWinners succeeded", tc.name)
		}
	}

	// 2. Persisted-pack isolation: raw 0xff inside one winner's Work isolates to that winner's Disposition.
	isoRef := wonLease(t, s)
	badAuth, _ := NewAuthorizationID(isoRef.LeaseID)
	okAuth1, _ := NewAuthorizationID(isoRef.LeaseID)
	okAuth2, _ := NewAuthorizationID(isoRef.LeaseID)
	commitOne(t, s, CommitRequest{Ref: isoRef, ReadVersion: 1, AppliedSeq: 2, Money: []MoneyOp{Book(7, 0)},
		Winners: []Winner{{AuthorizationID: okAuth2, Kind: "settle", Charge: 2, RecordID: "o5"}}})
	var isoPack bytes.Buffer
	fmt.Fprintf(&isoPack, `{"v":1,"winners":[{"a":%q,"kind":"reap","charge":1,"record_id":"o2","work":{"v":1,"est":10,"digest":%q,"snap":1,"counts":%s,"endpoint":"x`,
		badAuth, b64(testDigest32("iso")), string(marshalTestJSON(t, zeroCounts)))
	isoPack.WriteByte(0xff)
	fmt.Fprintf(&isoPack, `"}},{"a":%q,"kind":"settle","charge":4,"record_id":"o3"}]}`, okAuth1)
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		p := isoRef.params()
		p["body"] = isoPack.Bytes()
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    `UPDATE tr_lease_winners SET pack = @body, winner_count = 2 WHERE workspace_id = @w AND lease_id = @l AND commit_version = 1`,
			Params: p,
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.LoadWinners(ctx, isoRef); err != nil {
		t.Fatalf("isolation LoadWinners: %v", err)
	}
	if probs, err := s.CheckWinners(ctx, isoRef.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("isolation CheckWinners: %v %v", probs, err)
	}
	if d, err := s.Disposition(ctx, badAuth); err == nil {
		t.Fatalf("isolation bad winner succeeded: %+v", d)
	}
	if d, err := s.Disposition(ctx, okAuth1); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 4 {
		t.Fatalf("isolation sibling winner: %+v %v", d, err)
	}
	if d, err := s.Disposition(ctx, okAuth2); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 2 {
		t.Fatalf("isolation later pack winner: %+v %v", d, err)
	}

	// 3. Winner-to-record continuity, zero-reap drain PK checks, disposition-kind rejection, settled malformed body.
	ref := wonLease(t, s)
	execLease(t, ref, `UPDATE tr_lease SET state = 'draining', drained_by = 'owner',
		fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND), boundary_seq = 10,
		boundary_publish_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND)
		WHERE workspace_id = @w AND lease_id = @l`)
	aDue, _ := NewAuthorizationID(ref.LeaseID)
	aRec, _ := NewAuthorizationID(ref.LeaseID)
	aZero, _ := NewAuthorizationID(ref.LeaseID)
	aDispKind, _ := NewAuthorizationID(ref.LeaseID)
	aSettled, _ := NewAuthorizationID(ref.LeaseID)

	dueBodyBytes := marshalTestJSON(t, map[string]any{
		"lease": ref.LeaseID, "a": aDue, "est": 10, "charge": 6, "deadline": ts,
		"gseq": 1, "hash": b64(hash32), "usage": 30, "snap": 2,
		"basis": b64([]byte("basis")), "boot": b64([]byte("boot")),
		"counts": counts, "endpoint": "ep-due",
	})
	dueDig := sha256.Sum256(dueBodyBytes)
	recBodyBytes := marshalTestJSON(t, map[string]any{
		"v": 1, "lease": ref.LeaseID, "a": aRec, "est": 10, "charge": 0, "at": ts,
		"gseq": 1, "usage": b64([]byte(`{"tokens":0}`)), "snap": 3,
		"counts": zeroCounts, "endpoint": "ep-rec",
	})
	recDig := sha256.Sum256(recBodyBytes)
	zeroBodyBytes := marshalTestJSON(t, map[string]any{
		"v": 1, "lease": ref.LeaseID, "a": aZero, "est": 10, "charge": 0, "at": ts,
	})
	zeroDig := sha256.Sum256(zeroBodyBytes)
	dispBodyBytes := marshalTestJSON(t, map[string]any{
		"v": 1, "lease": ref.LeaseID, "a": aDispKind, "est": 10, "charge": 0, "at": ts,
	})
	dispDig := sha256.Sum256(dispBodyBytes)
	moneyZero := []byte(`{"charge":0,"est":10}`)

	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease_drain", map[string]any{
		"workspace_id": ref.Workspace, "lease_id": ref.LeaseID, "authorization_id": aZero,
		"record_id": "reap-" + aZero, "kind": "reap", "charge": int64(0), "estimate": int64(10),
		"door_raise": int64(0), "record_digest": zeroDig[:], "money": moneyZero,
		"snapshot_owner_seq": int64(0), "cause": "reap", "commit_ts": spanner.CommitTimestamp,
	})}); err != nil {
		t.Fatal(err)
	}
	commitOne(t, s, CommitRequest{Ref: ref, ReadVersion: 1, AppliedSeq: 10, Money: []MoneyOp{Book(6, 0)},
		Winners: []Winner{
			{AuthorizationID: aDue, Kind: "reap", Charge: 6, RecordID: "o5",
				Work: marshalTestJSON(t, map[string]any{"v": 1, "est": 10, "digest": b64(dueDig[:]), "snap": 2, "counts": counts, "endpoint": "ep-due"})},
			{AuthorizationID: aRec, Kind: "reap", Charge: 0, FromDrain: true, RecordID: "reap-" + aRec,
				Work: marshalTestJSON(t, map[string]any{"v": 1, "est": 10, "digest": b64(recDig[:]), "snap": 3, "cause": "reap", "money": b64(moneyZero), "counts": zeroCounts, "endpoint": "ep-rec"})},
			{AuthorizationID: aZero, Kind: "reap", Charge: 0, FromDrain: true, RecordID: "reap-" + aZero,
				Work: marshalTestJSON(t, map[string]any{"v": 1, "est": 10, "digest": b64(zeroDig[:]), "cause": "reap", "money": b64(moneyZero)})},
		}})

	dDueW, err := s.Disposition(ctx, aDue)
	if err != nil || dDueW.From != "winner" || dDueW.SnapshotSeq != (spanner.NullInt64{Int64: 2, Valid: true}) ||
		dDueW.Snapshot == nil || dDueW.Snapshot.Charge != 6 || dDueW.Snapshot.Counts != counts {
		t.Fatalf("aDue winner: %+v %v", dDueW, err)
	}
	dRecW, err := s.Disposition(ctx, aRec)
	if err != nil || dRecW.From != "winner" || dRecW.SnapshotSeq != (spanner.NullInt64{Int64: 3, Valid: true}) ||
		dRecW.Snapshot == nil || dRecW.Snapshot.Counts != zeroCounts || dRecW.Snapshot.Charge != 0 {
		t.Fatalf("aRec winner: %+v %v", dRecW, err)
	}
	dZeroW, err := s.Disposition(ctx, aZero)
	if err != nil || dZeroW.From != "winner" || dZeroW.SnapshotSeq != (spanner.NullInt64{Int64: 0, Valid: true}) || dZeroW.Snapshot != nil {
		t.Fatalf("aZero winner: %+v %v", dZeroW, err)
	}

	// Mutating the drain row breaks zero-reap confirmation; each mutation writes the full row so no column leaks across cases.
	drainBase := map[string]any{
		"workspace_id": ref.Workspace, "lease_id": ref.LeaseID, "authorization_id": aZero,
		"record_id": "reap-" + aZero, "kind": "reap", "charge": int64(0), "estimate": int64(10),
		"door_raise": int64(0), "record_digest": zeroDig[:], "money": moneyZero,
		"snapshot_owner_seq": int64(0), "cause": "reap", "commit_ts": spanner.CommitTimestamp,
	}
	for _, tc := range []struct {
		name  string
		patch map[string]any
	}{
		{"door_raise 1", map[string]any{"door_raise": int64(1)}},
		{"seq 1", map[string]any{"snapshot_owner_seq": int64(1)}},
		{"seq null", map[string]any{"snapshot_owner_seq": spanner.NullInt64{}}},
		{"money bad", map[string]any{"money": []byte(`{"charge":0,"est":10,"ceil":20}`)}},
		{"digest bad", map[string]any{"record_digest": testDigest32("other")}},
		{"estimate bad", map[string]any{"estimate": int64(11)}},
		{"cause bad", map[string]any{"cause": "other"}},
	} {
		upd := maps.Clone(drainBase)
		maps.Copy(upd, tc.patch)
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertOrUpdateMap("tr_lease_drain", upd)}); err != nil {
			t.Fatal(err)
		}
		if d, err := s.Disposition(ctx, aZero); err == nil {
			t.Errorf("drain patch %q accepted: %+v", tc.name, d)
		}
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Delete("tr_lease_drain",
		spanner.Key{ref.Workspace, ref.LeaseID, aZero, "reap-" + aZero})}); err != nil {
		t.Fatal(err)
	}
	if d, err := s.Disposition(ctx, aZero); err == nil {
		t.Errorf("deleted drain row accepted: %+v", d)
	}

	// Write records and test retained-lease fallback (closed/auditor) + post-delete continuity.
	if err := s.WriteRecords(ctx, []LeaseRecord{
		{AuthorizationID: aDue, Kind: "generation", Ref: ref, Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 6, Valid: true}, WinnerDigest: dueDig[:], Body: dueBodyBytes},
		{AuthorizationID: aRec, Kind: "activity", Ref: ref, Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: recDig[:], Body: recBodyBytes},
		{AuthorizationID: aZero, Kind: "generation", Ref: ref, Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: zeroDig[:], Body: zeroBodyBytes},
		{AuthorizationID: aDispKind, Kind: "disposition", Ref: ref, Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: dispDig[:], Body: dispBodyBytes},
		{AuthorizationID: aSettled, Kind: "generation", Ref: ref, Outcome: "settled", Cost: spanner.NullInt64{Int64: 4, Valid: true}, Body: []byte("not-json")},
	}); err != nil {
		t.Fatal(err)
	}
	execLease(t, ref, closeIt)
	if d, err := s.Disposition(ctx, aDispKind); err == nil {
		t.Fatalf("closed lease disposition-kind reap fell through: %+v", d)
	}
	if d, err := s.Disposition(ctx, aSettled); err != nil || d.Outcome != "settled" || d.Cost.Int64 != 4 {
		t.Fatalf("settled malformed body: %+v %v", d, err)
	}
	// Delete tr_lease_winners row to exercise retained-lease record fallback, then delete tr_lease.
	execLease(t, ref, `DELETE FROM tr_lease_winners WHERE workspace_id = @w AND lease_id = @l AND commit_version = 2`)
	checkContinuity := func(phase string) {
		t.Helper()
		for _, tc := range []struct {
			a    string
			want Disposition
		}{{aDue, dDueW}, {aRec, dRecW}, {aZero, dZeroW}} {
			got, err := s.Disposition(ctx, tc.a)
			if err != nil || got.From != "record" || got.SnapshotSeq != tc.want.SnapshotSeq || !reflect.DeepEqual(got.Snapshot, tc.want.Snapshot) {
				t.Fatalf("%s %s: got %+v %v, want seq=%+v snap=%+v", phase, tc.a, got, err, tc.want.SnapshotSeq, tc.want.Snapshot)
			}
		}
		if d, err := s.Disposition(ctx, aDispKind); err == nil {
			t.Fatalf("%s disposition-kind reap succeeded: %+v", phase, d)
		}
		if d, err := s.Disposition(ctx, aSettled); err != nil || d.Outcome != "settled" {
			t.Fatalf("%s settled malformed body: %+v %v", phase, d, err)
		}
	}
	checkContinuity("retained-without-winner")
	execLease(t, ref, `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`)
	checkContinuity("after-lease-delete")
}
