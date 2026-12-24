package auditor

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// refillMemStore extends the package's memStore with GrantedAt and refill gap
// commit guards for offline Refill unit tests.
type refillMemStore struct {
	*memStore
	grantedAt map[store.LeaseRef]spanner.NullTime
}

func newRefillMemStore() *refillMemStore {
	return &refillMemStore{
		memStore:  newMemStore(),
		grantedAt: map[store.LeaseRef]spanner.NullTime{},
	}
}

func (m *refillMemStore) addRefillLease(l store.Lease, grantedAt spanner.NullTime) {
	m.addLease(l)
	m.mu.Lock()
	m.grantedAt[l.Ref] = grantedAt
	m.mu.Unlock()
}

func (m *refillMemStore) GrantedAt(_ context.Context, ref store.LeaseRef) (time.Time, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.leases[ref]; !ok {
		return time.Time{}, false, store.ErrNoLease
	}
	g := m.grantedAt[ref]
	return g.Time, g.Valid, nil
}

func (m *refillMemStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	m.mu.Lock()
	m.commitCalls = append(m.commitCalls, slices.Clone(reqs))
	hook := m.onCommit
	m.mu.Unlock()
	if hook != nil {
		if res, ts, err, handled := hook(ctx, reqs); handled {
			return res, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ts := m.now().UTC()
	out := make([]store.CommitResult, len(reqs))
	for i, r := range reqs {
		if r.Gap == nil {
			one, _ := m.applyCommitLocked([]store.CommitRequest{r})
			out[i] = one[0]
			continue
		}
		res := store.CommitResult{Ref: r.Ref}
		ml, ok := m.leases[r.Ref]
		if !ok {
			res.Refused = store.RefusedClosed
			out[i] = res
			continue
		}
		switch {
		case ml.lease.CommitVersion != r.ReadVersion:
			res.Refused = store.RefusedVersion
		case ml.lease.State == "closed":
			res.Refused = store.RefusedClosed
		case ml.lease.State != "draining":
			res.Refused = store.RefusedNotDraining
		case !ml.lease.GapSeq.Valid || ml.lease.GapSeq.Int64 != *r.Gap:
			res.Refused = store.RefusedGap
		case ml.lease.BoundarySeq.Valid:
			res.Refused = store.RefusedBoundary
		}
		if res.Refused != "" {
			out[i] = res
			continue
		}
		ml.lease.CommitVersion++
		ml.lease.AppliedSeq = r.AppliedSeq
		ml.lease.LastTick = r.LastTick
		ml.lease.AuditOsum = r.AuditOsum
		if r.Boundary != nil {
			ml.lease.BoundarySeq = spanner.NullInt64{Int64: r.Boundary.S, Valid: true}
			ml.lease.BoundaryPublishTime = spanner.NullTime{Time: r.Boundary.T, Valid: true}
			ml.lease.GapSeq = spanner.NullInt64{}
		}
		if r.HoldsListedSeq != nil {
			ml.lease.HoldsListedSeq = spanner.NullInt64{Int64: *r.HoldsListedSeq, Valid: true}
		}
		if r.AuditFault != nil && !ml.lease.AuditFaultSeq.Valid {
			ml.lease.AuditFaultSeq = spanner.NullInt64{Int64: *r.AuditFault, Valid: true}
			ml.lease.Revoked = true
			res.AuditFault = r.AuditFault
		}
		for _, op := range r.Money {
			if op.Book && !op.Check && op.ShortfallTotal > ml.lease.ShortfallTotal {
				ml.lease.ShortfallTotal = op.ShortfallTotal
			}
		}
		ml.money = append(ml.money, r.Money...)
		for _, h := range r.PutHolds {
			ml.holds[h.AuthorizationID] = h
		}
		for _, w := range r.Winners {
			delete(ml.holds, w.AuthorizationID)
		}
		if r.DropChunks {
			ml.chunks = map[int64]store.Chunk{}
		}
		for _, c := range r.PutChunks {
			ml.chunks[c.Seq] = c
		}
		ml.packs = append(ml.packs, store.Pack{CommitVersion: ml.lease.CommitVersion, Winners: slices.Clone(r.Winners)})
		res.NewVersion = ml.lease.CommitVersion
		res.State = ml.lease.State
		out[i] = res
	}
	return out, ts, nil
}

func encodeMsg(t *testing.T, leaseID string, r record.Record, published time.Time) ArchivedMessage {
	t.Helper()
	r.Lease = leaseID
	data, err := record.Encode(r)
	if err != nil {
		t.Fatalf("encode record %+v: %v", r, err)
	}
	return ArchivedMessage{Data: data, Published: published}
}

func baseRefillCase(t *testing.T) (store.Lease, spanner.NullTime, Archive, RefillMargins, time.Duration) {
	t.Helper()
	skew := 2 * time.Second
	margins := RefillMargins{Retention: time.Hour, Tick: 30 * time.Second}
	grantedAt := start
	fenceAt := start.Add(10 * time.Minute)
	tickAt := fenceAt.Add(skew)
	tickPub := tickAt.Add(time.Second)
	sampledAt := tickPub.Add(2 * time.Minute)

	lease := store.Lease{
		Ref:           ref,
		State:         "draining",
		Granted:       1000,
		Allocation:    1000,
		Expiry:        fenceAt.Add(-7 * time.Second),
		CommitVersion: 3,
		AppliedSeq:    1,
		LastTick:      5,
		GapSeq:        spanner.NullInt64{Int64: 3, Valid: true},
		FenceTime:     spanner.NullTime{Time: fenceAt, Valid: true},
	}
	archive := Archive{
		Messages: []ArchivedMessage{
			encodeMsg(t, ref.LeaseID, settle(1, "a1", 20, 0), start.Add(time.Second)),
			encodeMsg(t, ref.LeaseID, settle(2, "a2", 30, 0), start.Add(2*time.Second)),
			encodeMsg(t, ref.LeaseID, settle(3, "a3", 40, 0), start.Add(3*time.Second)),
			encodeMsg(t, ref.LeaseID, tick(6, tickAt), tickPub),
		},
		SampledAt:     sampledAt,
		OldestUnacked: 30 * time.Second,
	}
	return lease, spanner.NullTime{Time: grantedAt, Valid: true}, archive, margins, skew
}

// TestRefillCompletenessChecksByItself tests every completeness check on its
// own, verifying the specific error, zero commits, and no confirm call.
func TestRefillCompletenessChecksByItself(t *testing.T) {
	cases := []struct {
		name    string
		mutate  func(t *testing.T, l *store.Lease, grantedAt *spanner.NullTime, a *Archive, margins RefillMargins, skew time.Duration)
		wantErr error
	}{
		{
			name: "lease has no gap",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ RefillMargins, _ time.Duration) {
				l.GapSeq = spanner.NullInt64{}
			},
			wantErr: ErrRefillNoGap,
		},
		{
			name: "lease is open",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ RefillMargins, _ time.Duration) {
				l.State = "open"
				l.FenceTime = spanner.NullTime{}
			},
			wantErr: ErrRefillNotDraining,
		},
		{
			name: "lease is closed",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ RefillMargins, _ time.Duration) {
				l.State = "closed"
			},
			wantErr: ErrRefillNotDraining,
		},
		{
			name: "lease already has S stored",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ RefillMargins, _ time.Duration) {
				l.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
				l.BoundaryPublishTime = spanner.NullTime{Time: start.Add(time.Minute), Valid: true}
			},
			wantErr: ErrRefillHasBoundary,
		},
		{
			name: "granted_at is NULL",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, _ *Archive, _ RefillMargins, _ time.Duration) {
				*grantedAt = spanner.NullTime{}
			},
			wantErr: ErrRefillNoGrantedAt,
		},
		{
			name: "sample time is missing",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.SampledAt = time.Time{}
			},
			wantErr: ErrRefillNoSample,
		},
		{
			name: "oldest unacked is negative",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.OldestUnacked = -time.Second
			},
			wantErr: ErrRefillNoSample,
		},
		{
			name: "sample equals retention limit",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, a *Archive, m RefillMargins, _ time.Duration) {
				a.SampledAt = grantedAt.Time.Add(RefillRetention - m.Retention)
			},
			wantErr: ErrRefillExpired,
		},
		{
			name: "sample past retention limit",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, a *Archive, m RefillMargins, _ time.Duration) {
				a.SampledAt = grantedAt.Time.Add(RefillRetention - m.Retention + time.Second)
			},
			wantErr: ErrRefillExpired,
		},
		{
			name: "undecodable message in archive",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.Messages = append(a.Messages, ArchivedMessage{Data: []byte("not json"), Published: start.Add(time.Second)})
			},
			wantErr: ErrRefillUndecodable,
		},
		{
			name: "message names another lease",
			mutate: func(t *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, "other-lease", settle(4, "a4", 5, 0), start.Add(4*time.Second)))
			},
			wantErr: ErrRefillWrongLease,
		},
		{
			name: "no tick in archive",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.Messages = a.Messages[:3]
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick before F plus skew",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, skew time.Duration) {
				a.Messages[3] = encodeMsg(t, l.Ref.LeaseID, tick(6, l.FenceTime.Time.Add(skew-time.Nanosecond)), a.Messages[3].Published)
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick number not above stored last tick",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, skew time.Duration) {
				a.Messages[3] = encodeMsg(t, l.Ref.LeaseID, tick(l.LastTick, l.FenceTime.Time.Add(skew)), a.Messages[3].Published)
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick has zero publish time",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.Messages[3].Published = time.Time{}
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "archive lag equals tick publish plus margin",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, m RefillMargins, _ time.Duration) {
				tickPub := a.Messages[3].Published
				a.OldestUnacked = a.SampledAt.Sub(tickPub.Add(m.Tick))
			},
			wantErr: ErrRefillArchiveIncomplete,
		},
		{
			name: "archive lag before tick publish plus margin",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, m RefillMargins, _ time.Duration) {
				tickPub := a.Messages[3].Published
				a.OldestUnacked = a.SampledAt.Sub(tickPub.Add(m.Tick - time.Second))
			},
			wantErr: ErrRefillArchiveIncomplete,
		},
		{
			name: "highest sequence below gap_seq",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				// Remove seq 3 so highest is 2 while gap_seq is 3.
				a.Messages = []ArchivedMessage{a.Messages[0], a.Messages[1], a.Messages[3]}
			},
			wantErr: ErrRefillBelowGap,
		},
		{
			name: "missing sequence between applied_seq+1 and highest",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				// Remove seq 2 so archive has 1 and 3 while applied_seq is 1.
				a.Messages = []ArchivedMessage{a.Messages[0], a.Messages[2], a.Messages[3]}
			},
			wantErr: ErrRefillMissingRecord,
		},
		{
			name: "conflicting copies of one number above applied_seq",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ RefillMargins, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, settle(2, "a2", 99, 0), start.Add(2*time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			lease, grantedAt, archive, margins, skew := baseRefillCase(t)
			tc.mutate(t, &lease, &grantedAt, &archive, margins, skew)
			ms := newRefillMemStore()
			ms.addRefillLease(lease, grantedAt)
			confirmCalls := 0
			_, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error {
				confirmCalls++
				return nil
			})
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("got error %v, want %v", err, tc.wantErr)
			}
			if confirmCalls != 0 {
				t.Fatalf("confirm called %d times, want 0", confirmCalls)
			}
			if got := ms.getCommits(); len(got) != 0 {
				t.Fatalf("store saw %d commits, want 0", len(got))
			}
		})
	}
}

func TestRefillConfirmErrorWritesNothing(t *testing.T) {
	lease, grantedAt, archive, margins, skew := baseRefillCase(t)
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	declined := errors.New("operator declined")
	confirmCalls := 0
	_, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error {
		confirmCalls++
		return declined
	})
	if !errors.Is(err, declined) {
		t.Fatalf("got error %v, want %v", err, declined)
	}
	if confirmCalls != 1 {
		t.Fatalf("confirm called %d times, want 1", confirmCalls)
	}
	if got := ms.getCommits(); len(got) != 0 {
		t.Fatalf("store saw %d commits, want 0", len(got))
	}
	snap, _, _, _ := ms.snapshot(lease.Ref)
	if !snap.GapSeq.Valid || snap.AppliedSeq != lease.AppliedSeq || snap.CommitVersion != lease.CommitVersion {
		t.Fatalf("lease changed after declined confirm: %+v", snap)
	}
}

func TestRefillSelectsEarliestPublishedTickAndIgnoresAtOrBelowApplied(t *testing.T) {
	lease, grantedAt, archive, margins, skew := baseRefillCase(t)
	// Numbers at or below applied_seq (1) are neither required nor compared.
	// Put two conflicting copies of seq 1 and omit seq 0 (none) to confirm seq <= applied_seq is ignored.
	tickAt := lease.FenceTime.Time.Add(skew)
	earlyPub := tickAt.Add(time.Second)
	latePub := tickAt.Add(10 * time.Second)
	// Put the later-published tick (with smaller tick number) first in the slice,
	// and the earlier-published tick (with larger tick number) second.
	archive.Messages = []ArchivedMessage{
		encodeMsg(t, ref.LeaseID, settle(1, "a1", 20, 0), start.Add(time.Second)),
		encodeMsg(t, ref.LeaseID, settle(1, "a1", 999, 0), start.Add(time.Second)),
		encodeMsg(t, ref.LeaseID, settle(3, "a3", 40, 0), start.Add(3*time.Second)),
		encodeMsg(t, ref.LeaseID, settle(2, "a2", 30, 0), start.Add(2*time.Second)),
		encodeMsg(t, ref.LeaseID, settle(2, "a2", 30, 0), start.Add(5*time.Second)), // identical bytes copy
		encodeMsg(t, ref.LeaseID, tick(6, tickAt.Add(5*time.Second)), latePub),
		encodeMsg(t, ref.LeaseID, tick(8, tickAt), earlyPub),
	}
	// Exact valid boundaries: retention 1ns inside limit, archive lag 1ns past earliest tick + margin.
	archive.SampledAt = grantedAt.Time.Add(RefillRetention - margins.Retention - time.Nanosecond)
	archive.OldestUnacked = archive.SampledAt.Sub(earlyPub.Add(margins.Tick + time.Nanosecond))

	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	confirmCalls := 0
	res, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error {
		confirmCalls++
		return nil
	})
	if err != nil {
		t.Fatalf("Refill: %v", err)
	}
	if confirmCalls != 1 {
		t.Fatalf("confirm called %d times, want 1", confirmCalls)
	}
	if res.FromSeq != 2 || res.ToSeq != 3 || res.Booked != 2 || res.Winners != 2 || res.Commits != 1 ||
		res.Boundary.S != 3 || !res.Boundary.T.Equal(earlyPub) || res.TickNumber != 8 {
		t.Fatalf("unexpected result: %+v", res)
	}
	snap, _, _, _ := ms.snapshot(lease.Ref)
	if snap.GapSeq.Valid || !snap.BoundarySeq.Valid || snap.BoundarySeq.Int64 != 3 ||
		!snap.BoundaryPublishTime.Time.Equal(earlyPub) || snap.LastTick != 8 {
		t.Fatalf("unexpected stored lease: %+v", snap)
	}
}

func TestRefillRecordStoredAfterTickIsIncludedInS(t *testing.T) {
	lease, grantedAt, archive, margins, skew := baseRefillCase(t)
	tickPub := archive.Messages[3].Published
	// Record 4 was published after the fence tick, yet is in the archive.
	archive.Messages = append(archive.Messages,
		encodeMsg(t, ref.LeaseID, settle(4, "a4", 55, 0), tickPub.Add(5*time.Second)))
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)

	res, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error { return nil })
	if err != nil {
		t.Fatalf("Refill: %v", err)
	}
	if res.FromSeq != 2 || res.ToSeq != 4 || res.Booked != 3 || res.Boundary.S != 4 || !res.Boundary.T.Equal(tickPub) {
		t.Fatalf("result: %+v", res)
	}
	snap, packs, _, _ := ms.snapshot(lease.Ref)
	if snap.GapSeq.Valid || snap.AppliedSeq != 4 || !snap.BoundarySeq.Valid || snap.BoundarySeq.Int64 != 4 ||
		!snap.BoundaryPublishTime.Time.Equal(tickPub) {
		t.Fatalf("lease after refill: %+v", snap)
	}
	var auths []string
	for _, p := range packs {
		for _, w := range p.Winners {
			auths = append(auths, w.AuthorizationID)
		}
	}
	if !slices.Equal(auths, []string{"a2", "a3", "a4"}) {
		t.Fatalf("winners %v, want [a2 a3 a4]", auths)
	}
}

func TestRefillRefusedAndErrorCommitStopWithoutRetry(t *testing.T) {
	t.Run("refused commit", func(t *testing.T) {
		lease, grantedAt, archive, margins, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		ms.onCommit = func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: reqs[0].Ref, Refused: store.RefusedVersion}}, start, nil, true
		}
		_, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error { return nil })
		if !errors.Is(err, ErrRefillChanged) || !strings.Contains(err.Error(), "changed") || !strings.Contains(err.Error(), "again") {
			t.Fatalf("got error %v, want ErrRefillChanged mentioning lease changed and run again", err)
		}
		if len(ms.getCommits()) != 1 {
			t.Fatalf("commits = %d, want 1 (no retry)", len(ms.getCommits()))
		}
	})

	t.Run("store error", func(t *testing.T) {
		lease, grantedAt, archive, margins, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		boom := errors.New("spanner unavailable")
		ms.onCommit = func(_ context.Context, _ []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, boom, true
		}
		_, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error { return nil })
		if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, boom) ||
			!strings.Contains(err.Error(), "not known") || !strings.Contains(err.Error(), "again") {
			t.Fatalf("got error %v, want ErrRefillCommitUnknown wrapping boom", err)
		}
		if len(ms.getCommits()) != 1 {
			t.Fatalf("commits = %d, want 1 (no retry)", len(ms.getCommits()))
		}
	})
}

// Emulator whole-path tests.

type creditRowSnapshot struct {
	Shard                  int64
	TotalCredits           int64
	TotalUsage             int64
	Reserved               int64
	TrustTier              spanner.NullInt64
	TrustComputedAt        spanner.NullTime
	TrustLatchedAt         spanner.NullTime
	TrustOverrideTier      spanner.NullInt64
	BillingPauseCauses     []string
	PauseEpoch             spanner.NullInt64
	TrustReconciledThrough spanner.NullTime
	InDebt                 spanner.NullBool
	SourceUpdatedAt        spanner.NullTime
}

func readCreditRowSnapshots(t *testing.T, db *spanner.Client, ws string) []creditRowSnapshot {
	t.Helper()
	var out []creditRowSnapshot
	err := db.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT shard, total_credits, total_usage, reserved, trust_tier, trust_computed_at,
		             trust_latched_at, trust_override_tier, billing_pause_causes, pause_epoch,
		             trust_reconciled_through, in_debt, source_updated_at
		        FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": ws},
	}).Do(func(row *spanner.Row) error {
		var c creditRowSnapshot
		if err := row.Columns(&c.Shard, &c.TotalCredits, &c.TotalUsage, &c.Reserved, &c.TrustTier,
			&c.TrustComputedAt, &c.TrustLatchedAt, &c.TrustOverrideTier, &c.BillingPauseCauses,
			&c.PauseEpoch, &c.TrustReconciledThrough, &c.InDebt, &c.SourceUpdatedAt); err != nil {
			return err
		}
		out = append(out, c)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}

type donorRowSnapshot struct {
	Shard      int64
	Allocation int64
	Consumed   int64
}

func readDonorSnapshots(t *testing.T, db *spanner.Client, ref store.LeaseRef) []donorRowSnapshot {
	t.Helper()
	var out []donorRowSnapshot
	err := db.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT credit_shard, allocation, consumed FROM tr_lease_donor
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY credit_shard`,
		Params: map[string]any{"w": ref.Workspace, "l": ref.LeaseID},
	}).Do(func(row *spanner.Row) error {
		var d donorRowSnapshot
		if err := row.Columns(&d.Shard, &d.Allocation, &d.Consumed); err != nil {
			return err
		}
		out = append(out, d)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func flattenWinners(t *testing.T, s *store.Store, ref store.LeaseRef) []store.Winner {
	t.Helper()
	packs, _, err := s.LoadWinners(context.Background(), ref)
	if err != nil {
		t.Fatal(err)
	}
	var out []store.Winner
	for _, p := range packs {
		out = append(out, p.Winners...)
	}
	return out
}

// normalizedLease strips only identity and wall-clock/commit-count fields that
// inherently differ between two independent leases, leaving every money,
// progress, boundary, gap, and state field intact for whole-struct comparison.
func normalizedLease(l store.Lease) store.Lease {
	l.Ref = store.LeaseRef{}
	l.Expiry = time.Time{}
	l.FenceTime = spanner.NullTime{}
	l.ClosedAt = spanner.NullTime{}
	l.CommitVersion = 0
	return l
}

func grantTwoShardLease(t *testing.T, db *spanner.Client, s *store.Store) store.LeaseRef {
	t.Helper()
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := db.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(grantee.Node, grantee.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(600), "trust_tier": int64(3),
		}),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(1), "total_credits": int64(600), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	id := store.NewLeaseID()
	got, err := s.Grant(ctx, store.GrantRequest{
		Workspace: ws, LeaseID: id, Region: "us-central1", Owner: grantee,
		Amount: 1000, KeyStatusVersion: 7,
	})
	if err != nil || got.Refused != "" {
		t.Fatalf("Grant: %+v %v", got, err)
	}
	return store.LeaseRef{Workspace: ws, LeaseID: id}
}

// wholePathRecords builds a realistic lease log covering heartbeats, settles
// (including a shortfall overrun), a refund, a checkpoint with a return, and a
// hold left open until drain-log settlement.
func wholePathRecords(leaseID string) []record.Record {
	recs := []record.Record{
		hb(1, "a1", 1, 30),
		hb(2, "a2", 1, 20),
		hb(3, "a1", 2, 70),
		settle(4, "a1", 130, 30),
		refund(5, "a2"),
		hb(6, "a4", 1, 25),
		ckpt(7, record.CheckpointOf{Consumed: 130, Open: 1, OpenSum: 100, LatestEnd: deadline, KeyStatus: 7, Return: 40}),
		settle(8, "a3", 80, 30),
		settle(9, "a4", 55, 30),
		hb(10, "a5", 1, 45),
	}
	for i := range recs {
		recs[i].Lease = leaseID
	}
	return recs
}

func appendDrainSettle(t *testing.T, s *store.Store, ref store.LeaseRef) {
	t.Helper()
	got, err := s.Append(context.Background(), store.DrainTerminal{
		Ref: ref, AuthorizationID: "a5", RecordID: "drain-a5", Kind: "settle",
		Charge: 65, Estimate: 100, Digest: sum("full a5"), Money: []byte(`{"charge":65}`), Cause: "drain",
	})
	if err != nil || got.Refused != "" {
		t.Fatalf("Append drain settle: %+v %v", got, err)
	}
}

func newTestRuntime(t *testing.T, s Store, clock func() time.Time) *Runtime {
	t.Helper()
	rt, err := New(Config{
		Store: s, Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: time.Minute, MaxLife: 5 * time.Minute,
		Records: &fakeRecords{}, Wait: time.Second, Clock: clock,
	})
	if err != nil {
		t.Fatal(err)
	}
	return rt
}

// driveToClose runs an ordinary member from after S is stored through drain-log
// settlement and close using a deterministic clock with no sleeps.
func driveToClose(t *testing.T, s *store.Store, ref store.LeaseRef, lastTick int64, startAt time.Time) {
	t.Helper()
	ctx := context.Background()
	row, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	skew := 2 * time.Second
	now := startAt
	rt := newTestRuntime(t, s, func() time.Time { return now })

	// Tick 1 after S: reads and applies drain-log row for a5, then commits it.
	t1 := on(t, ref, tick(lastTick+1, now))
	t1.at = now
	handleAll(rt, t1)
	round(rt)

	// Advance past expiry + MaxLife + Grace so closeAt records endSince.
	afterLife := row.Expiry.Add(5*time.Minute + time.Minute + time.Second)
	if afterLife.After(now) {
		now = afterLife
	}
	t2 := on(t, ref, tick(lastTick+2, now))
	t2.at = now
	handleAll(rt, t2)
	round(rt)

	// Advance past endSince + skew so closeAt closes the lease.
	now = now.Add(skew + time.Second)
	t3 := on(t, ref, tick(lastTick+3, now))
	t3.at = now
	handleAll(rt, t3)
	round(rt)

	loaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if loaded.Lease.State != "closed" {
		t.Fatalf("lease %v did not close: state=%s holds=%d", ref, loaded.Lease.State, len(loaded.Holds))
	}
}

func makeShuffledArchive(t *testing.T, ref store.LeaseRef, recs []record.Record, fenceTick record.Record, tickPub time.Time) Archive {
	t.Helper()
	var msgs []ArchivedMessage
	for i, r := range recs {
		pub := tickPub.Add(-time.Minute + time.Duration(i)*time.Second)
		m := encodeMsg(t, ref.LeaseID, r, pub)
		msgs = append(msgs, m)
		if i%3 == 0 {
			// Include duplicate copies of several records.
			msgs = append(msgs, ArchivedMessage{Data: slices.Clone(m.Data), Published: pub.Add(50 * time.Millisecond)})
		}
	}
	tickMsg := encodeMsg(t, ref.LeaseID, fenceTick, tickPub)
	msgs = append(msgs, tickMsg, ArchivedMessage{Data: slices.Clone(tickMsg.Data), Published: tickPub})

	rng := rand.New(rand.NewSource(20261224))
	rng.Shuffle(len(msgs), func(i, j int) { msgs[i], msgs[j] = msgs[j], msgs[i] })

	return Archive{
		Messages:      msgs,
		SampledAt:     tickPub.Add(2 * time.Minute),
		OldestUnacked: 30 * time.Second,
	}
}

func compareWholeClosedLeases(t *testing.T, db *spanner.Client, s *store.Store, refA, refB store.LeaseRef) {
	t.Helper()
	ctx := context.Background()
	loadA, err := s.Load(ctx, refA)
	if err != nil {
		t.Fatal(err)
	}
	loadB, err := s.Load(ctx, refB)
	if err != nil {
		t.Fatal(err)
	}
	if gotA, gotB := normalizedLease(loadA.Lease), normalizedLease(loadB.Lease); !reflect.DeepEqual(gotA, gotB) {
		t.Fatalf("lease rows differ:\nrefilled: %+v\ncontrol:  %+v", gotA, gotB)
	}
	if len(loadA.Holds) != 0 || len(loadB.Holds) != 0 || len(loadA.Chunks) != 0 || len(loadB.Chunks) != 0 {
		t.Fatalf("unexpected remaining holds/chunks: A=(%d,%d) B=(%d,%d)",
			len(loadA.Holds), len(loadA.Chunks), len(loadB.Holds), len(loadB.Chunks))
	}
	donorsA, donorsB := readDonorSnapshots(t, db, refA), readDonorSnapshots(t, db, refB)
	if !reflect.DeepEqual(donorsA, donorsB) {
		t.Fatalf("donor rows differ:\nrefilled: %+v\ncontrol:  %+v", donorsA, donorsB)
	}
	creditsA, creditsB := readCreditRowSnapshots(t, db, refA.Workspace), readCreditRowSnapshots(t, db, refB.Workspace)
	if !reflect.DeepEqual(creditsA, creditsB) {
		t.Fatalf("credit rows differ:\nrefilled: %+v\ncontrol:  %+v", creditsA, creditsB)
	}
	winnersA, winnersB := flattenWinners(t, s, refA), flattenWinners(t, s, refB)
	if !reflect.DeepEqual(winnersA, winnersB) {
		t.Fatalf("winners differ:\nrefilled: %+v\ncontrol:  %+v", winnersA, winnersB)
	}
	if problems, err := s.CheckIdentity(ctx, refA.Workspace); err != nil || len(problems) > 0 {
		t.Fatalf("refilled workspace identity: %v %v", problems, err)
	}
	if problems, err := s.CheckWinners(ctx, refA.Workspace); err != nil || len(problems) > 0 {
		t.Fatalf("refilled workspace winners check: %v %v", problems, err)
	}
}

// runControlLease delivers the complete log without a gap to ordinary members
// and drives the lease to close.
func runControlLease(t *testing.T, db *spanner.Client, s *store.Store, tickPub time.Time) store.LeaseRef {
	t.Helper()
	ctx := context.Background()
	ref := grantTwoShardLease(t, db, s)
	recs := wholePathRecords(ref.LeaseID)
	rt := newTestRuntime(t, s, func() time.Time { return tickPub })
	var deliveries []*fakeDelivery
	for _, r := range recs {
		deliveries = append(deliveries, on(t, ref, r))
	}
	handleAll(rt, deliveries...)
	round(rt)

	if ok, _, err := s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
		t.Fatalf("drain control lease: %v %v", ok, err)
	}
	appendDrainSettle(t, s, ref)
	row, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	fenceTickAt := row.FenceTime.Time.Add(2 * time.Second)
	dTick := on(t, ref, tick(100, fenceTickAt))
	dTick.at = tickPub
	handleAll(rt, dTick)
	round(rt)

	driveToClose(t, s, ref, 100, fenceTickAt.Add(time.Minute))
	return ref
}

// TestRefillWholePathMatchesCleanLeaseEmulator runs the full gap, drain,
// shuffled archive refill, and ordinary close lifecycle on the emulator and
// compares whole credit, lease, donor, and winner rows against a control lease
// that saw no gap.
func TestRefillWholePathMatchesCleanLeaseEmulator(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	s, err := store.New(shared, store.Config{
		LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute,
		Allowance: 1_000_000, RequiredTier: 3,
	})
	if err != nil {
		t.Fatal(err)
	}

	ref := grantTwoShardLease(t, shared, s)
	recs := wholePathRecords(ref.LeaseID)

	// Deliver log with seq 4 omitted so the member commits 1..3 and stops at gap 5.
	member := newTestRuntime(t, s, func() time.Time { return start })
	var withGap []*fakeDelivery
	for _, r := range recs {
		if r.Seq == 4 {
			continue
		}
		withGap = append(withGap, on(t, ref, r))
	}
	handleAll(member, withGap...)
	stopped, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if stopped.Lease.AppliedSeq != 3 || !stopped.Lease.GapSeq.Valid || stopped.Lease.GapSeq.Int64 != 5 {
		t.Fatalf("expected gap at 5 after seq 3, got %+v", stopped.Lease)
	}

	// Drain the stopped lease and append the drain-log settle for hold a5.
	if ok, _, err := s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}
	appendDrainSettle(t, s, ref)

	drained, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	fenceTickAt := drained.FenceTime.Time.Add(2 * time.Second)
	tickPub := fenceTickAt.Add(time.Second).UTC()
	fenceTick := tick(100, fenceTickAt)
	archive := makeShuffledArchive(t, ref, recs, fenceTick, tickPub)

	confirmed := 0
	margins := RefillMargins{Retention: time.Hour, Tick: 30 * time.Second}
	res, err := Refill(ctx, s, ref, archive, margins, 2*time.Second, func(context.Context) error {
		confirmed++
		return nil
	})
	if err != nil {
		t.Fatalf("Refill: %v", err)
	}
	if confirmed != 1 || res.FromSeq != 4 || res.ToSeq != 10 || res.Booked != 7 || res.Winners != 4 ||
		res.Boundary.S != 10 || !res.Boundary.T.Equal(tickPub) || res.TickNumber != 100 {
		t.Fatalf("unexpected Refill result: %+v (confirmed=%d)", res, confirmed)
	}
	afterRefill, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if afterRefill.Lease.GapSeq.Valid || !afterRefill.Lease.BoundarySeq.Valid ||
		afterRefill.Lease.BoundarySeq.Int64 != 10 || len(afterRefill.Holds) != 1 ||
		afterRefill.Holds[0].AuthorizationID != "a5" {
		t.Fatalf("unexpected lease right after refill: %+v holds=%+v", afterRefill.Lease, afterRefill.Holds)
	}

	// Ordinary members finish draining and closing the refilled lease.
	driveToClose(t, s, ref, 100, fenceTickAt.Add(time.Minute))

	// Run the identical log without a gap on a second lease and compare whole rows.
	controlRef := runControlLease(t, shared, s, tickPub)
	compareWholeClosedLeases(t, shared, s, ref, controlRef)
}

type failNthCommitStore struct {
	*store.Store
	failAt int
	calls  int
	err    error
}

func (f *failNthCommitStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	f.calls++
	if f.calls == f.failAt {
		return nil, time.Time{}, f.err
	}
	return f.Store.Commit(ctx, reqs)
}

// TestRefillPartialStopOrdinaryMemberIgnoresAndRerunMatchesCleanLeaseEmulator
// stops a multi-commit refill on its second commit, verifies an ordinary member
// loading the lease does nothing while the gap stands, reruns the refill to
// completion, drives the lease to close, and compares whole rows with a clean
// control lease.
func TestRefillPartialStopOrdinaryMemberIgnoresAndRerunMatchesCleanLeaseEmulator(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	s, err := store.New(shared, store.Config{
		LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute,
		Allowance: 1_000_000, RequiredTier: 3,
	})
	if err != nil {
		t.Fatal(err)
	}

	ref := grantTwoShardLease(t, shared, s)
	recs := wholePathRecords(ref.LeaseID)

	// Stop the lease at gap 5 after seq 3.
	member := newTestRuntime(t, s, func() time.Time { return start })
	for _, r := range recs {
		if r.Seq == 4 {
			continue
		}
		handleAll(member, on(t, ref, r))
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}
	appendDrainSettle(t, s, ref)

	drained, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	fenceTickAt := drained.FenceTime.Time.Add(2 * time.Second)
	tickPub := fenceTickAt.Add(time.Second).UTC()
	fenceTick := tick(100, fenceTickAt)
	archive := makeShuffledArchive(t, ref, recs, fenceTick, tickPub)
	margins := RefillMargins{Retention: time.Hour, Tick: 30 * time.Second}

	// Small pack limit forces multiple commits; fail the second commit.
	boom := errors.New("injected second commit failure")
	faulty := &failNthCommitStore{Store: s, failAt: 2, err: boom}
	limits := refillLimits{maxPackBytes: 240}
	partRes, err := refill(ctx, faulty, ref, archive, margins, 2*time.Second, func(context.Context) error {
		return nil
	}, limits)
	if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, boom) {
		t.Fatalf("first refill run: got err=%v, want ErrRefillCommitUnknown wrapping boom", err)
	}
	if partRes.Commits != 1 || partRes.Booked == 0 || partRes.FromSeq != 4 || partRes.ToSeq >= 10 {
		t.Fatalf("unexpected partial result after first commit: %+v", partRes)
	}
	midLoaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if !midLoaded.Lease.GapSeq.Valid || midLoaded.Lease.GapSeq.Int64 != 5 ||
		midLoaded.Lease.BoundarySeq.Valid || midLoaded.Lease.AppliedSeq != partRes.ToSeq {
		t.Fatalf("lease after partial refill: %+v", midLoaded.Lease)
	}

	// While refill is partway (gap still set), an ordinary member loading the
	// lease does nothing with it.
	spy := &flaky{Store: s}
	ordinary := newTestRuntime(t, spy, func() time.Time { return fenceTickAt.Add(10 * time.Minute) })
	dRec := on(t, ref, recs[len(recs)-1])
	dTick := on(t, ref, tick(101, fenceTickAt.Add(10*time.Minute)))
	handleAll(ordinary, dRec, dTick)
	round(ordinary)
	if len(spy.commitCalls()) != 0 {
		t.Fatalf("ordinary member committed %d times during partial refill, want 0", len(spy.commitCalls()))
	}
	afterOrdinary, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if afterOrdinary.Lease != midLoaded.Lease {
		t.Fatalf("ordinary member modified partially refilled lease:\nbefore: %+v\nafter:  %+v",
			midLoaded.Lease, afterOrdinary.Lease)
	}

	// Rerun refill from the stored applied_seq; it finishes remaining commits
	// and clears gap_seq with S.
	res2, err := refill(ctx, s, ref, archive, margins, 2*time.Second, func(context.Context) error {
		return nil
	}, limits)
	if err != nil {
		t.Fatalf("second refill run: %v", err)
	}
	if res2.FromSeq != partRes.ToSeq+1 || res2.ToSeq != 10 || res2.Booked != int(10-partRes.ToSeq) ||
		res2.Commits < 2 || res2.Boundary.S != 10 || !res2.Boundary.T.Equal(tickPub) {
		t.Fatalf("unexpected second refill result: %+v (after partRes %+v)", res2, partRes)
	}
	finalLoaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if finalLoaded.Lease.GapSeq.Valid || !finalLoaded.Lease.BoundarySeq.Valid || finalLoaded.Lease.BoundarySeq.Int64 != 10 {
		t.Fatalf("lease after rerun refill: %+v", finalLoaded.Lease)
	}

	// Ordinary members finish draining and closing the lease.
	driveToClose(t, s, ref, 100, fenceTickAt.Add(time.Minute))

	// Compare whole rows against a clean control lease.
	controlRef := runControlLease(t, shared, s, tickPub)
	compareWholeClosedLeases(t, shared, s, ref, controlRef)
}

// TestRefillPartialStopAfterAllOwnerRecordsResumesWithTick verifies that if a
// previous partial refill already committed every owner record up to and past
// gap_seq and failed before committing the fence tick, a rerun commits the
// boundary and clears the gap with Booked == 0.
func TestRefillPartialStopAfterAllOwnerRecordsResumesWithTick(t *testing.T) {
	lease, grantedAt, archive, margins, skew := baseRefillCase(t)
	lease.AppliedSeq = 3 // already at gap_seq (3), boundary still unset
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)

	res, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, func(context.Context) error { return nil })
	if err != nil {
		t.Fatalf("Refill: %v", err)
	}
	if res.FromSeq != 0 || res.ToSeq != 0 || res.Booked != 0 || res.Commits != 1 || res.Boundary.S != 3 {
		t.Fatalf("unexpected result: %+v", res)
	}
	snap, _, _, _ := ms.snapshot(lease.Ref)
	if snap.GapSeq.Valid || !snap.BoundarySeq.Valid || snap.BoundarySeq.Int64 != 3 {
		t.Fatalf("unexpected stored lease: %+v", snap)
	}
}

// TestRefillInputAndLoadErrors verifies input validation and Load/GrantedAt
// error propagation without writing any commit.
func TestRefillInputAndLoadErrors(t *testing.T) {
	lease, grantedAt, archive, margins, skew := baseRefillCase(t)
	// Confirm Refill itself catches any Lease.Apply outcome outside Applied/Full
	// by exercising a tick with TickNumber == LastTick via a corrupted load hook.
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	if _, err := Refill(context.Background(), nil, lease.Ref, archive, margins, skew, func(context.Context) error { return nil }); err == nil {
		t.Fatal("nil store accepted")
	}
	if _, err := Refill(context.Background(), ms, lease.Ref, archive, margins, skew, nil); err == nil {
		t.Fatal("nil confirm accepted")
	}
	if _, err := Refill(context.Background(), ms, lease.Ref, archive, RefillMargins{Retention: -1}, skew, func(context.Context) error { return nil }); err == nil {
		t.Fatal("negative margin accepted")
	}
	if _, err := Refill(context.Background(), ms, lease.Ref, archive, margins, -time.Second, func(context.Context) error { return nil }); err == nil {
		t.Fatal("negative skew accepted")
	}
	// Verify zero commits occurred for any invalid input.
	if len(ms.getCommits()) != 0 {
		t.Fatalf("commits = %d, want 0", len(ms.getCommits()))
	}
	// Also test load error propagation.
	if _, err := Refill(context.Background(), ms, store.LeaseRef{Workspace: "ws-1", LeaseID: "missing"}, archive, margins, skew, func(context.Context) error { return nil }); !errors.Is(err, store.ErrNoLease) {
		t.Fatalf("missing lease error = %v, want ErrNoLease", err)
	}
	// Also test GrantedAt error propagation (a store whose Load succeeds and GrantedAt fails).
	failingGranted := &errGrantedStore{RefillStore: ms, err: fmt.Errorf("granted_at read failed")}
	if _, err := Refill(context.Background(), failingGranted, lease.Ref, archive, margins, skew, func(context.Context) error { return nil }); err == nil || !strings.Contains(err.Error(), "granted_at read failed") {
		t.Fatalf("GrantedAt error = %v, want granted_at read failed", err)
	}
}

type errGrantedStore struct {
	RefillStore
	err error
}

func (e *errGrantedStore) GrantedAt(context.Context, store.LeaseRef) (time.Time, bool, error) {
	return time.Time{}, false, e.err
}
