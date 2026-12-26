package auditor

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"reflect"
	"slices"
	"strings"
	"sync"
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

func baseRefillCase(t *testing.T) (store.Lease, spanner.NullTime, Archive, time.Duration) {
	t.Helper()
	skew := 2 * time.Second
	grantedAt := start
	fenceAt := start.Add(10 * time.Minute)
	tickAt := fenceAt.Add(skew)
	tickPub := tickAt.Add(time.Second)
	sampledAt := tickPub.Add(RefillTickMargin + time.Minute)

	lease := store.Lease{
		Ref:           ref,
		Region:        "us-central1",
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
	return lease, spanner.NullTime{Time: grantedAt, Valid: true}, archive, skew
}

// TestRefillCompletenessChecksByItself tests every completeness check on its
// own, verifying the specific error, zero commits, and no confirm call.
func TestRefillCompletenessChecksByItself(t *testing.T) {
	cases := []struct {
		name       string
		mutate     func(t *testing.T, l *store.Lease, grantedAt *spanner.NullTime, a *Archive, skew time.Duration)
		wantErr    error
		wantSubstr string
	}{
		{
			name: "lease has no gap",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ time.Duration) {
				l.GapSeq = spanner.NullInt64{}
			},
			wantErr: ErrRefillNoGap,
		},
		{
			name: "lease is open",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ time.Duration) {
				l.State = "open"
				l.FenceTime = spanner.NullTime{}
			},
			wantErr: ErrRefillNotDraining,
		},
		{
			name: "lease is closed",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ time.Duration) {
				l.State = "closed"
			},
			wantErr: ErrRefillNotDraining,
		},
		{
			name: "lease already has S stored",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, _ *Archive, _ time.Duration) {
				l.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
				l.BoundaryPublishTime = spanner.NullTime{Time: start.Add(time.Minute), Valid: true}
			},
			wantErr: ErrRefillHasBoundary,
		},
		{
			name: "granted_at is NULL",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, _ *Archive, _ time.Duration) {
				*grantedAt = spanner.NullTime{}
			},
			wantErr: ErrRefillNoGrantedAt,
		},
		{
			name: "sample time is missing",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.SampledAt = time.Time{}
			},
			wantErr: ErrRefillNoSample,
		},
		{
			name: "sample taken before lease granted",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, a *Archive, _ time.Duration) {
				// Place granted_at just after SampledAt so every other check passes.
				grantedAt.Time = a.SampledAt.Add(time.Nanosecond)
			},
			wantErr: ErrRefillNoSample,
		},
		{
			name: "oldest unacked is negative",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.OldestUnacked = -time.Second
			},
			wantErr: ErrRefillNoSample,
		},
		{
			name: "sample equals retention limit",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, a *Archive, _ time.Duration) {
				a.SampledAt = grantedAt.Time.Add(RefillRetention - RefillRetentionMargin)
			},
			wantErr: ErrRefillExpired,
		},
		{
			name: "sample past retention limit",
			mutate: func(_ *testing.T, _ *store.Lease, grantedAt *spanner.NullTime, a *Archive, _ time.Duration) {
				a.SampledAt = grantedAt.Time.Add(RefillRetention - RefillRetentionMargin + time.Second)
			},
			wantErr: ErrRefillExpired,
		},
		{
			name: "undecodable message in archive",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append(a.Messages, ArchivedMessage{Data: []byte("not json"), Published: start.Add(time.Second)})
			},
			wantErr: ErrRefillUndecodable,
		},
		{
			name: "message names another lease",
			mutate: func(t *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, "other-lease", settle(4, "a4", 5, 0), start.Add(4*time.Second)))
			},
			wantErr: ErrRefillWrongLease,
		},
		{
			name: "no tick in archive",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = a.Messages[:3]
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick before F plus skew",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, skew time.Duration) {
				a.Messages[3] = encodeMsg(t, l.Ref.LeaseID, tick(6, l.FenceTime.Time.Add(skew-time.Nanosecond)), a.Messages[3].Published)
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick number not above stored last tick",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, skew time.Duration) {
				a.Messages[3] = encodeMsg(t, l.Ref.LeaseID, tick(l.LastTick, l.FenceTime.Time.Add(skew)), a.Messages[3].Published)
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "tick has zero publish time",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages[3].Published = time.Time{}
			},
			wantErr: ErrRefillNoFenceTick,
		},
		{
			name: "archive lag equals tick publish plus margin",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				tickPub := a.Messages[3].Published
				a.OldestUnacked = a.SampledAt.Sub(tickPub.Add(RefillTickMargin))
			},
			wantErr: ErrRefillArchiveIncomplete,
		},
		{
			name: "archive lag before tick publish plus margin",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				tickPub := a.Messages[3].Published
				a.OldestUnacked = a.SampledAt.Sub(tickPub.Add(RefillTickMargin - time.Second))
			},
			wantErr: ErrRefillArchiveIncomplete,
		},
		{
			name: "highest sequence below gap_seq",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				// Remove seq 3 so highest is 2 while gap_seq is 3.
				a.Messages = []ArchivedMessage{a.Messages[0], a.Messages[1], a.Messages[3]}
			},
			wantErr: ErrRefillBelowGap,
		},
		{
			name: "archive has only a tick when applied_seq reached gap_seq",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				l.AppliedSeq = l.GapSeq.Int64
				a.Messages = []ArchivedMessage{a.Messages[3]}
			},
			wantErr: ErrRefillBelowGap,
		},
		{
			name: "archive highest below gap_seq when applied_seq reached gap_seq",
			mutate: func(_ *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				l.AppliedSeq = l.GapSeq.Int64
				a.Messages = []ArchivedMessage{a.Messages[0], a.Messages[1], a.Messages[3]}
			},
			wantErr: ErrRefillBelowGap,
		},
		{
			name: "missing sequence between applied_seq+1 and highest",
			mutate: func(_ *testing.T, _ *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				// Remove seq 2 so archive has 1 and 3 while applied_seq is 1.
				a.Messages = []ArchivedMessage{a.Messages[0], a.Messages[2], a.Messages[3]}
			},
			wantErr: ErrRefillMissingRecord,
		},
		{
			name: "missing sequence above gap_seq",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				// Archive holds 2, 3, and 5 with gap_seq at 3, missing 4.
				a.Messages = []ArchivedMessage{
					a.Messages[1],
					a.Messages[2],
					encodeMsg(t, l.Ref.LeaseID, settle(5, "a5", 60, 0), start.Add(5*time.Second)),
					a.Messages[3],
				}
			},
			wantErr:    ErrRefillMissingRecord,
			wantSubstr: "missing sequence 4",
		},
		{
			name: "missing sequence at gap_seq",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				// Archive holds 1, 2, and 4 with applied_seq 1 and gap_seq 3, missing 3.
				a.Messages = []ArchivedMessage{
					a.Messages[0],
					a.Messages[1],
					encodeMsg(t, l.Ref.LeaseID, settle(4, "a4", 50, 0), start.Add(4*time.Second)),
					a.Messages[3],
				}
			},
			wantErr:    ErrRefillMissingRecord,
			wantSubstr: "missing sequence 3",
		},
		{
			name: "conflicting copies of one number above applied_seq",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, settle(2, "a2", 99, 0), start.Add(2*time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
		{
			name: "conflicting copies of one number at or below applied_seq",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, settle(1, "a1", 999, 0), start.Add(time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
		{
			name: "conflicting copies with same charge and different shortfall second",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, settle(2, "a2", 30, 5), start.Add(2*time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
		{
			name: "conflicting copies with same charge and different shortfall first",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages = append([]ArchivedMessage{
					encodeMsg(t, l.Ref.LeaseID, settle(2, "a2", 30, 5), start.Add(2*time.Second)),
				}, a.Messages...)
			},
			wantErr: ErrRefillConflictingCopy,
		},
		{
			name: "conflicting heartbeat copies with running charge 30 then 90",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages[1] = encodeMsg(t, l.Ref.LeaseID, hb(2, "a2", 1, 30), start.Add(2*time.Second))
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, hb(2, "a2", 1, 90), start.Add(2*time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
		{
			name: "conflicting heartbeat copies with running charge 90 then 30",
			mutate: func(t *testing.T, l *store.Lease, _ *spanner.NullTime, a *Archive, _ time.Duration) {
				a.Messages[1] = encodeMsg(t, l.Ref.LeaseID, hb(2, "a2", 1, 90), start.Add(2*time.Second))
				a.Messages = append(a.Messages, encodeMsg(t, l.Ref.LeaseID, hb(2, "a2", 1, 30), start.Add(2*time.Second)))
			},
			wantErr: ErrRefillConflictingCopy,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			lease, grantedAt, archive, skew := baseRefillCase(t)
			tc.mutate(t, &lease, &grantedAt, &archive, skew)
			ms := newRefillMemStore()
			ms.addRefillLease(lease, grantedAt)
			confirmCalls := 0
			_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
				confirmCalls++
				return nil
			})
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("got error %v, want %v", err, tc.wantErr)
			}
			if tc.wantSubstr != "" && !strings.Contains(err.Error(), tc.wantSubstr) {
				t.Fatalf("got error %q, want substring %q", err.Error(), tc.wantSubstr)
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

func TestRefillRetentionAndTickMarginLiterals(t *testing.T) {
	t.Run("retention at 31 days less one hour is refused", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		archive.SampledAt = grantedAt.Time.Add(31*24*time.Hour - time.Hour)
		archive.OldestUnacked = 0
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		confirmCalls := 0
		_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
			confirmCalls++
			return nil
		})
		if !errors.Is(err, ErrRefillExpired) {
			t.Fatalf("got error %v, want %v", err, ErrRefillExpired)
		}
		if confirmCalls != 0 || len(ms.getCommits()) != 0 {
			t.Fatalf("confirmCalls=%d commits=%d, want 0 and 0", confirmCalls, len(ms.getCommits()))
		}
	})

	t.Run("retention one nanosecond earlier is taken", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		archive.SampledAt = grantedAt.Time.Add(31*24*time.Hour - time.Hour - time.Nanosecond)
		archive.OldestUnacked = 0
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		if _, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }); err != nil {
			t.Fatalf("Refill: %v", err)
		}
	})

	t.Run("tick margin at exactly five minutes is refused", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		tickPub := archive.Messages[3].Published
		archive.SampledAt = tickPub.Add(10 * time.Minute)
		archive.OldestUnacked = archive.SampledAt.Sub(tickPub.Add(5 * time.Minute))
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		confirmCalls := 0
		_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
			confirmCalls++
			return nil
		})
		if !errors.Is(err, ErrRefillArchiveIncomplete) {
			t.Fatalf("got error %v, want %v", err, ErrRefillArchiveIncomplete)
		}
		if confirmCalls != 0 || len(ms.getCommits()) != 0 {
			t.Fatalf("confirmCalls=%d commits=%d, want 0 and 0", confirmCalls, len(ms.getCommits()))
		}
	})

	t.Run("tick margin one nanosecond past five minutes is taken", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		tickPub := archive.Messages[3].Published
		archive.SampledAt = tickPub.Add(10 * time.Minute)
		archive.OldestUnacked = archive.SampledAt.Sub(tickPub.Add(5*time.Minute + time.Nanosecond))
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		if _, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }); err != nil {
			t.Fatalf("Refill: %v", err)
		}
	})

	t.Run("tick margin at exactly five minutes with empty backlog is refused", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		tickPub := archive.Messages[3].Published
		archive.SampledAt = tickPub.Add(5 * time.Minute)
		archive.OldestUnacked = 0
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		confirmCalls := 0
		_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
			confirmCalls++
			return nil
		})
		if !errors.Is(err, ErrRefillArchiveIncomplete) {
			t.Fatalf("got error %v, want %v", err, ErrRefillArchiveIncomplete)
		}
		if confirmCalls != 0 || len(ms.getCommits()) != 0 {
			t.Fatalf("confirmCalls=%d commits=%d, want 0 and 0", confirmCalls, len(ms.getCommits()))
		}
	})

	t.Run("tick margin one nanosecond past five minutes with empty backlog is taken", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		tickPub := archive.Messages[3].Published
		archive.SampledAt = tickPub.Add(5*time.Minute + time.Nanosecond)
		archive.OldestUnacked = 0
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		if _, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }); err != nil {
			t.Fatalf("Refill: %v", err)
		}
	})
}

func TestRefillConfirmErrorWritesNothing(t *testing.T) {
	lease, grantedAt, archive, skew := baseRefillCase(t)
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	declined := errors.New("operator declined")
	confirmCalls := 0
	_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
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

func TestRefillConfirmRunsBeforeAnyCommitInMultiCommitRefill(t *testing.T) {
	makeMulti := func(t *testing.T) (store.Lease, spanner.NullTime, Archive, time.Duration, refillLimits) {
		t.Helper()
		lease, grantedAt, archive, skew := baseRefillCase(t)
		archive.Messages = append(archive.Messages,
			encodeMsg(t, ref.LeaseID, settle(4, "a4", 50, 0), start.Add(4*time.Second)))
		// A 1-byte pack ceiling splits after every winner, forcing several commits.
		return lease, grantedAt, archive, skew, refillLimits{maxPackBytes: 1}
	}

	t.Run("confirm runs before first commit", func(t *testing.T) {
		lease, grantedAt, archive, skew, limits := makeMulti(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		commitsAtConfirm := -1
		res, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
			commitsAtConfirm = len(ms.getCommits())
			return nil
		}, limits)
		if err != nil {
			t.Fatalf("refill: %v", err)
		}
		if commitsAtConfirm != 0 {
			t.Fatalf("commits before confirm = %d, want 0", commitsAtConfirm)
		}
		if res.Commits < 2 {
			t.Fatalf("commits = %d, want at least 2", res.Commits)
		}
	})

	t.Run("declined confirm leaves store untouched", func(t *testing.T) {
		lease, grantedAt, archive, skew, limits := makeMulti(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		declined := errors.New("operator said no")
		commitsAtConfirm := -1
		confirmCalls := 0
		_, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
			confirmCalls++
			commitsAtConfirm = len(ms.getCommits())
			return declined
		}, limits)
		if !errors.Is(err, declined) {
			t.Fatalf("got error %v, want %v", err, declined)
		}
		if confirmCalls != 1 || commitsAtConfirm != 0 || len(ms.getCommits()) != 0 {
			t.Fatalf("confirmCalls=%d commitsAtConfirm=%d totalCommits=%d, want 1, 0, 0",
				confirmCalls, commitsAtConfirm, len(ms.getCommits()))
		}
		snap, packs, holds, chunks := ms.snapshot(lease.Ref)
		if snap != lease || len(packs) != 0 || len(holds) != 0 || len(chunks) != 0 {
			t.Fatalf("store mutated after declined confirm: lease=%+v packs=%d holds=%d chunks=%d",
				snap, len(packs), len(holds), len(chunks))
		}
	})
}

func TestRefillSelectsEarliestPublishedTickAndIgnoresAtOrBelowApplied(t *testing.T) {
	lease, grantedAt, archive, skew := baseRefillCase(t)
	// Identical copies at or below applied_seq (1) are compared and then passed
	// over on replay. Conflicting copies are refused in TestRefillCompletenessChecksByItself.
	tickAt := lease.FenceTime.Time.Add(skew)
	prePub := tickAt
	earlyPub := tickAt.Add(time.Second)
	latePub := tickAt.Add(10 * time.Second)
	// Include an earlier tick just before F plus skew so the test confirms only
	// qualifying ticks compete, then put the later-published qualifying tick
	// ahead of the earlier-published one.
	archive.Messages = []ArchivedMessage{
		encodeMsg(t, ref.LeaseID, settle(1, "a1", 20, 0), start.Add(time.Second)),
		encodeMsg(t, ref.LeaseID, settle(1, "a1", 20, 0), start.Add(4*time.Second)), // identical copy <= applied_seq
		encodeMsg(t, ref.LeaseID, settle(3, "a3", 40, 0), start.Add(3*time.Second)),
		encodeMsg(t, ref.LeaseID, settle(2, "a2", 30, 0), start.Add(2*time.Second)),
		encodeMsg(t, ref.LeaseID, settle(2, "a2", 30, 0), start.Add(5*time.Second)), // identical bytes copy
		encodeMsg(t, ref.LeaseID, tick(7, tickAt.Add(-time.Nanosecond)), prePub),
		encodeMsg(t, ref.LeaseID, tick(6, tickAt.Add(5*time.Second)), latePub),
		encodeMsg(t, ref.LeaseID, tick(8, tickAt), earlyPub),
	}
	// Exact valid boundaries: retention 1ns inside limit, archive lag 1ns past earliest tick + margin.
	archive.SampledAt = grantedAt.Time.Add(RefillRetention - RefillRetentionMargin - time.Nanosecond)
	archive.OldestUnacked = archive.SampledAt.Sub(earlyPub.Add(RefillTickMargin + time.Nanosecond))

	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	confirmCalls := 0
	res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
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
	lease, grantedAt, archive, skew := baseRefillCase(t)
	tickPub := archive.Messages[3].Published
	// Record 4 was published after the fence tick, yet is in the archive.
	archive.Messages = append(archive.Messages,
		encodeMsg(t, ref.LeaseID, settle(4, "a4", 55, 0), tickPub.Add(5*time.Second)))
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)

	res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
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

// TestRefillCountsStoredWinners verifies that winners already stored for the
// lease remain decided during refill replay, so a later terminal books nothing
// more and a handoff manifest does not reopen the hold.
func TestRefillCountsStoredWinners(t *testing.T) {
	t.Run("second terminal for stored winner books nothing more", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		lease.Consumed = 20
		lease.AuditOsum = 20
		archive.Messages[1] = encodeMsg(t, ref.LeaseID, settle(2, "a1", 75, 0), start.Add(2*time.Second))

		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		ms.mu.Lock()
		ms.leases[lease.Ref].packs = []store.Pack{{
			CommitVersion: lease.CommitVersion,
			Winners: []store.Winner{{
				AuthorizationID: "a1",
				Kind:            "settle",
				Charge:          20,
				RecordID:        "o1",
				Work:            workOf(settle(1, "a1", 20, 0)),
			}},
		}}
		ms.mu.Unlock()

		res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
		if err != nil {
			t.Fatalf("Refill: %v", err)
		}
		if res.FromSeq != 2 || res.ToSeq != 3 || res.Booked != 2 || res.Winners != 1 || res.Commits != 1 || res.Boundary.S != 3 {
			t.Fatalf("unexpected result: %+v", res)
		}
		commits := ms.getCommits()
		if len(commits) != 1 || len(commits[0]) != 1 {
			t.Fatalf("commits = %d, want 1", len(commits))
		}
		req := commits[0][0]
		if len(req.Winners) != 1 || req.Winners[0].AuthorizationID != "a3" || req.Winners[0].Charge != 40 {
			t.Fatalf("commit winners = %+v, want only a3 for 40", req.Winners)
		}
		if !reflect.DeepEqual(req.Money, []store.MoneyOp{store.Book(40, 0)}) {
			t.Fatalf("commit money = %+v, want only Book(40, 0)", req.Money)
		}
		if req.AuditOsum != 135 {
			t.Fatalf("commit audit_osum = %d, want 135", req.AuditOsum)
		}
	})

	t.Run("handoff manifest does not reopen stored winner", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		lease.Consumed = 20
		lease.AuditOsum = 20
		held := []record.HeldHold{
			{Auth: "a1", Estimate: 100, Deadline: deadline, Boot: boot},
			{Auth: "a2", Estimate: 50, Deadline: deadline, Boot: boot},
		}
		archive.Messages[1] = encodeMsg(t, ref.LeaseID, chunkRec(2, held...), start.Add(2*time.Second))
		archive.Messages[2] = encodeMsg(t, ref.LeaseID, manifestRec(3, digestOf(t, held...), 2), start.Add(3*time.Second))

		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		ms.mu.Lock()
		ms.leases[lease.Ref].packs = []store.Pack{{
			CommitVersion: lease.CommitVersion,
			Winners: []store.Winner{{
				AuthorizationID: "a1",
				Kind:            "settle",
				Charge:          20,
				RecordID:        "o1",
				Work:            workOf(settle(1, "a1", 20, 0)),
			}},
		}}
		ms.mu.Unlock()

		res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
		if err != nil {
			t.Fatalf("Refill: %v", err)
		}
		if res.FromSeq != 2 || res.ToSeq != 3 || res.Booked != 2 || res.Winners != 0 || res.Commits != 1 || res.Boundary.S != 3 {
			t.Fatalf("unexpected result: %+v", res)
		}
		commits := ms.getCommits()
		if len(commits) != 1 || len(commits[0]) != 1 {
			t.Fatalf("commits = %d, want 1", len(commits))
		}
		req := commits[0][0]
		if len(req.PutHolds) != 1 || req.PutHolds[0].AuthorizationID != "a2" || !req.PutHolds[0].Listed {
			t.Fatalf("commit holds = %+v, want only listed hold a2", req.PutHolds)
		}
		if req.HoldsListedSeq == nil || *req.HoldsListedSeq != 3 {
			t.Fatalf("commit holds_listed_seq = %v, want 3", req.HoldsListedSeq)
		}
		loaded, err := ms.Load(context.Background(), lease.Ref)
		if err != nil {
			t.Fatalf("Load: %v", err)
		}
		if len(loaded.Holds) != 1 || loaded.Holds[0].AuthorizationID != "a2" {
			t.Fatalf("stored holds = %+v, want only a2", loaded.Holds)
		}
	})
}

func TestRefillHandoffChunkAcrossRunsRestoresListedHold(t *testing.T) {
	lease, grantedAt, archive, skew := baseRefillCase(t)
	held := []record.HeldHold{
		{Auth: "a2", Estimate: 50, Deadline: deadline, Boot: boot},
	}
	archive.Messages[1] = encodeMsg(t, ref.LeaseID, chunkRec(2, held...), start.Add(2*time.Second))
	archive.Messages[2] = encodeMsg(t, ref.LeaseID, manifestRec(3, digestOf(t, held...), 2), start.Add(3*time.Second))

	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)

	// Cap mutations at the cost of chunk 2 so manifest 3 forces a flush after seq 2.
	loaded, err := ms.Load(context.Background(), lease.Ref)
	if err != nil {
		t.Fatal(err)
	}
	sim, err := Load(lease.Ref, loaded, skew)
	if err != nil {
		t.Fatal(err)
	}
	rec2, err := record.Decode(archive.Messages[1].Data)
	if err != nil {
		t.Fatal(err)
	}
	if out, err := sim.Apply(rec2, archive.Messages[1].Published); err != nil || out != Applied {
		t.Fatalf("simulate apply chunk 2: out=%v err=%v", out, err)
	}
	limits := refillLimits{maxCommitMutations: sim.commitMutations()}

	lostErr := errors.New("connection reset after chunk commit")
	wrapper := &lostFirstCommitAnswerStore{refillMemStore: ms, lostErr: lostErr}
	res1, err := refill(context.Background(), wrapper, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
	if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, lostErr) {
		t.Fatalf("first run: got err=%v, want ErrRefillCommitUnknown wrapping lostErr", err)
	}
	if res1 != (RefillResult{}) {
		t.Fatalf("first run reported progress %+v for lost commit, want zero", res1)
	}
	mid, _, _, _ := ms.snapshot(lease.Ref)
	if !mid.GapSeq.Valid || mid.GapSeq.Int64 != 3 || mid.AppliedSeq != 2 || mid.BoundarySeq.Valid {
		t.Fatalf("lease after chunk commit with lost answer: %+v", mid)
	}

	res2, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
	if err != nil {
		t.Fatalf("second run: %v", err)
	}
	if res2.FromSeq != 3 || res2.ToSeq != 3 || res2.Booked != 1 || res2.Commits != 1 || res2.Boundary.S != 3 {
		t.Fatalf("second run result: %+v", res2)
	}
	after, err := ms.Load(context.Background(), lease.Ref)
	if err != nil {
		t.Fatalf("Load after second run: %v", err)
	}
	if after.Lease.GapSeq.Valid || !after.Lease.BoundarySeq.Valid || after.Lease.BoundarySeq.Int64 != 3 ||
		!after.Lease.HoldsListedSeq.Valid || after.Lease.HoldsListedSeq.Int64 != 3 {
		t.Fatalf("lease after second run: %+v", after.Lease)
	}
	if len(after.Holds) != 1 || after.Holds[0].AuthorizationID != "a2" || !after.Holds[0].Listed || len(after.Chunks) != 0 {
		t.Fatalf("stored holds=%+v chunks=%d, want listed hold a2 and 0 chunks", after.Holds, len(after.Chunks))
	}
}

func TestRefillRefusedAndErrorCommitStopWithoutRetry(t *testing.T) {
	t.Run("refused commit", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		ms.onCommit = func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: reqs[0].Ref, Refused: store.RefusedVersion}}, start, nil, true
		}
		_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
		if !errors.Is(err, ErrRefillChanged) || !strings.Contains(err.Error(), "changed") || !strings.Contains(err.Error(), "again") {
			t.Fatalf("got error %v, want ErrRefillChanged mentioning lease changed and run again", err)
		}
		if len(ms.getCommits()) != 1 {
			t.Fatalf("commits = %d, want 1 (no retry)", len(ms.getCommits()))
		}
	})

	t.Run("store error", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		boom := errors.New("spanner unavailable")
		ms.onCommit = func(_ context.Context, _ []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, boom, true
		}
		_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
		if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, boom) ||
			!strings.Contains(err.Error(), "not known") || !strings.Contains(err.Error(), "again") {
			t.Fatalf("got error %v, want ErrRefillCommitUnknown wrapping boom", err)
		}
		if len(ms.getCommits()) != 1 {
			t.Fatalf("commits = %d, want 1 (no retry)", len(ms.getCommits()))
		}
	})
}

func TestRefillFenceTickErrorBranchesKeepGap(t *testing.T) {
	t.Run("stored handoff chunks split tick commit and keep gap on error", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		ms.mu.Lock()
		ms.leases[lease.Ref].chunks[1] = store.Chunk{Seq: 1, Holds: []byte("[]")}
		ms.mu.Unlock()

		// Compute the exact mutation budget after records 2 and 3 so applying
		// the fence tick (which drops stored chunks) returns Full.
		loaded, err := ms.Load(context.Background(), lease.Ref)
		if err != nil {
			t.Fatal(err)
		}
		sim, err := Load(lease.Ref, loaded, skew)
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range archive.Messages[1:3] {
			r, err := record.Decode(m.Data)
			if err != nil {
				t.Fatal(err)
			}
			if out, err := sim.Apply(r, m.Published); err != nil || out != Applied {
				t.Fatalf("simulate apply %d: out=%v err=%v", r.Seq, out, err)
			}
		}
		limits := refillLimits{maxCommitMutations: sim.commitMutations()}

		// When the pre-tick flush commit fails, refill returns the error and leaves gap_seq set.
		boom := errors.New("flush before tick failed")
		ms.onCommit = func(_ context.Context, _ []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, boom, true
		}
		res, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
		if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, boom) {
			t.Fatalf("got err=%v, want ErrRefillCommitUnknown wrapping boom", err)
		}
		if res != (RefillResult{}) {
			t.Fatalf("got partial result %+v on failed flush, want zero", res)
		}
		snap, _, _, chunks := ms.snapshot(lease.Ref)
		if !snap.GapSeq.Valid || snap.GapSeq.Int64 != 3 || snap.BoundarySeq.Valid || len(chunks) != 1 {
			t.Fatalf("lease changed on failed flush: %+v chunks=%d", snap, len(chunks))
		}

		// With a healthy store, the same budget flushes owner records first and drops chunks on the tick commit.
		ms.onCommit = nil
		res, err = refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
		if err != nil {
			t.Fatalf("refill with chunk split: %v", err)
		}
		if res.Commits != 2 || res.Boundary.S != 3 {
			t.Fatalf("got result %+v, want 2 commits and S=3", res)
		}
		snap, _, _, chunks = ms.snapshot(lease.Ref)
		if snap.GapSeq.Valid || !snap.BoundarySeq.Valid || snap.BoundarySeq.Int64 != 3 || len(chunks) != 0 {
			t.Fatalf("lease after chunk split: %+v chunks=%d", snap, len(chunks))
		}
	})

	t.Run("tick does not fit empty commit", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		lease.AppliedSeq = 3
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		limits := refillLimits{
			applyTick: func(*Lease, record.Record, time.Time) (Outcome, error) {
				return Full, nil
			},
		}
		res, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
		if err == nil || !strings.Contains(err.Error(), "exceeds empty commit budget") {
			t.Fatalf("got err=%v, want empty commit budget error", err)
		}
		if res != (RefillResult{}) || len(ms.getCommits()) != 0 {
			t.Fatalf("res=%+v commits=%d, want zero", res, len(ms.getCommits()))
		}
		snap, _, _, _ := ms.snapshot(lease.Ref)
		if !snap.GapSeq.Valid || snap.GapSeq.Int64 != 3 || snap.BoundarySeq.Valid {
			t.Fatalf("lease changed: %+v", snap)
		}
	})

	t.Run("tick sets no boundary", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		lease.AppliedSeq = 3
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		limits := refillLimits{
			applyTick: func(l *Lease, r record.Record, published time.Time) (Outcome, error) {
				r.TickAt = lease.FenceTime.Time.Add(-time.Second)
				return l.Apply(r, published)
			},
		}
		res, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
		if err == nil || !strings.Contains(err.Error(), "did not set boundary S") {
			t.Fatalf("got err=%v, want missing boundary error", err)
		}
		if res != (RefillResult{}) || len(ms.getCommits()) != 0 {
			t.Fatalf("res=%+v commits=%d, want zero", res, len(ms.getCommits()))
		}
		snap, _, _, _ := ms.snapshot(lease.Ref)
		if !snap.GapSeq.Valid || snap.GapSeq.Int64 != 3 || snap.BoundarySeq.Valid {
			t.Fatalf("lease changed: %+v", snap)
		}
	})

	t.Run("zero fence time returns unexpected tick outcome", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		lease.FenceTime = spanner.NullTime{Time: time.Time{}, Valid: true}
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
		if err == nil || !strings.Contains(err.Error(), "unexpected apply outcome") {
			t.Fatalf("got err=%v, want unexpected apply outcome error", err)
		}
		if res != (RefillResult{}) || len(ms.getCommits()) != 0 {
			t.Fatalf("res=%+v commits=%d, want zero", res, len(ms.getCommits()))
		}
		snap, _, _, _ := ms.snapshot(lease.Ref)
		if !snap.GapSeq.Valid || snap.GapSeq.Int64 != 3 || snap.BoundarySeq.Valid {
			t.Fatalf("lease changed: %+v", snap)
		}
	})
}

func TestRefillCommitOnceRejectsUnexpectedStoreAnswer(t *testing.T) {
	otherRef := store.LeaseRef{Workspace: ref.Workspace, LeaseID: "other-lease"}
	cases := []struct {
		name   string
		answer func(req store.CommitRequest) ([]store.CommitResult, time.Time)
	}{
		{
			name: "zero results",
			answer: func(store.CommitRequest) ([]store.CommitResult, time.Time) {
				return nil, start
			},
		},
		{
			name: "two results",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				valid := store.CommitResult{Ref: req.Ref, NewVersion: req.ReadVersion + 1, State: "draining"}
				return []store.CommitResult{valid, valid}, start
			},
		},
		{
			name: "zero commit time",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: req.Ref, NewVersion: req.ReadVersion + 1, State: "draining"}}, time.Time{}
			},
		},
		{
			name: "different lease ref",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: otherRef, NewVersion: req.ReadVersion + 1, State: "draining"}}, start
			},
		},
		{
			name: "same commit version",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: req.Ref, NewVersion: req.ReadVersion, State: "draining"}}, start
			},
		},
		{
			name: "version jumped by two",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: req.Ref, NewVersion: req.ReadVersion + 2, State: "draining"}}, start
			},
		},
		{
			name: "state open",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: req.Ref, NewVersion: req.ReadVersion + 1, State: "open"}}, start
			},
		},
		{
			name: "state closed",
			answer: func(req store.CommitRequest) ([]store.CommitResult, time.Time) {
				return []store.CommitResult{{Ref: req.Ref, NewVersion: req.ReadVersion + 1, State: "closed"}}, start
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			lease, grantedAt, archive, skew := baseRefillCase(t)
			ms := newRefillMemStore()
			ms.addRefillLease(lease, grantedAt)
			ms.onCommit = func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				res, ts := tc.answer(reqs[0])
				return res, ts, nil, true
			}
			got, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil })
			if !errors.Is(err, ErrRefillCommitUnknown) {
				t.Fatalf("got error %v, want %v", err, ErrRefillCommitUnknown)
			}
			if got != (RefillResult{}) {
				t.Fatalf("got progress %+v, want zero", got)
			}
			if len(ms.getCommits()) != 1 {
				t.Fatalf("commits = %d, want 1", len(ms.getCommits()))
			}
		})
	}

	t.Run("second commit bad answer reports only first commit progress", func(t *testing.T) {
		lease, grantedAt, archive, skew := baseRefillCase(t)
		ms := newRefillMemStore()
		ms.addRefillLease(lease, grantedAt)
		calls := 0
		ms.onCommit = func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			calls++
			if calls == 2 {
				return []store.CommitResult{{Ref: reqs[0].Ref, NewVersion: reqs[0].ReadVersion + 1, State: "open"}}, start, nil, true
			}
			return nil, time.Time{}, nil, false
		}
		got, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil },
			refillLimits{maxPackBytes: 1})
		if !errors.Is(err, ErrRefillCommitUnknown) {
			t.Fatalf("got error %v, want %v", err, ErrRefillCommitUnknown)
		}
		if got.Commits != 1 || got.FromSeq != 2 || got.ToSeq != 2 || got.Booked != 1 || got.Winners != 1 ||
			got.Boundary != (store.Boundary{}) || got.TickNumber != 0 {
			t.Fatalf("unexpected progress %+v, want only commit 1 (seq 2)", got)
		}
	})
}

type lostFirstCommitAnswerStore struct {
	*refillMemStore
	lostErr error
	dropped bool
}

func (l *lostFirstCommitAnswerStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	res, ts, err := l.refillMemStore.Commit(ctx, reqs)
	if err != nil {
		return res, ts, err
	}
	if !l.dropped {
		l.dropped = true
		return nil, time.Time{}, l.lostErr
	}
	return res, ts, nil
}

func TestRefillLostCommitAnswerRerunBooksOnce(t *testing.T) {
	lease, grantedAt, archive, skew := baseRefillCase(t)
	archive.Messages = append(archive.Messages,
		encodeMsg(t, ref.LeaseID, settle(4, "a4", 50, 0), start.Add(4*time.Second)))
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)

	lostErr := errors.New("connection reset after commit")
	wrapper := &lostFirstCommitAnswerStore{refillMemStore: ms, lostErr: lostErr}
	limits := refillLimits{maxPackBytes: 1}

	res1, err := refill(context.Background(), wrapper, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
	if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, lostErr) {
		t.Fatalf("first run: got err=%v, want ErrRefillCommitUnknown wrapping lostErr", err)
	}
	if res1 != (RefillResult{}) {
		t.Fatalf("first run reported progress %+v for lost commit, want zero", res1)
	}
	mid, _, _, _ := ms.snapshot(lease.Ref)
	if !mid.GapSeq.Valid || mid.AppliedSeq != 2 || mid.CommitVersion != 4 || mid.BoundarySeq.Valid {
		t.Fatalf("lease after taken commit with lost answer: %+v", mid)
	}

	// Second run starts from stored applied_seq (2) and finishes with every record booked once.
	res2, err := refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error { return nil }, limits)
	if err != nil {
		t.Fatalf("second run: %v", err)
	}
	if res2.FromSeq != 3 || res2.ToSeq != 4 || res2.Booked != 2 || res2.Boundary.S != 4 {
		t.Fatalf("second run result: %+v", res2)
	}
	final, packs, _, _ := ms.snapshot(lease.Ref)
	if final.GapSeq.Valid || !final.BoundarySeq.Valid || final.BoundarySeq.Int64 != 4 || final.AppliedSeq != 4 {
		t.Fatalf("final lease: %+v", final)
	}
	var auths []string
	for _, p := range packs {
		for _, w := range p.Winners {
			auths = append(auths, w.AuthorizationID)
		}
	}
	if !slices.Equal(auths, []string{"a2", "a3", "a4"}) {
		t.Fatalf("winners = %v, want [a2 a3 a4]", auths)
	}
	ms.mu.Lock()
	money := slices.Clone(ms.leases[lease.Ref].money)
	ms.mu.Unlock()
	var totalCharge int64
	for _, op := range money {
		totalCharge += op.Charge
	}
	if len(money) != 3 || totalCharge != 120 {
		t.Fatalf("money ops = %+v (total %d), want 3 ops totaling 120", money, totalCharge)
	}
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
		Store: s, Region: "us-central1", Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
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
		SampledAt:     tickPub.Add(RefillTickMargin + time.Minute),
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

	beforeClose, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if beforeClose.Returned != 40 || beforeClose.Allocation != 990 {
		t.Fatalf("control lease before close returned=%d allocation=%d, want 40 and 990",
			beforeClose.Returned, beforeClose.Allocation)
	}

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
	res, err := Refill(ctx, s, ref, archive, 2*time.Second, func(context.Context) error {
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
	if afterRefill.Lease.Returned != 40 || afterRefill.Lease.Allocation != 990 {
		t.Fatalf("lease right after refill returned=%d allocation=%d, want 40 and 990",
			afterRefill.Lease.Returned, afterRefill.Lease.Allocation)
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

	// Small pack limit forces multiple commits; fail the second commit.
	boom := errors.New("injected second commit failure")
	faulty := &failNthCommitStore{Store: s, failAt: 2, err: boom}
	limits := refillLimits{maxPackBytes: 240}
	partRes, err := refill(ctx, faulty, ref, archive, 2*time.Second, func(context.Context) error {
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
	res2, err := refill(ctx, s, ref, archive, 2*time.Second, func(context.Context) error {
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
	if finalLoaded.Lease.GapSeq.Valid || !finalLoaded.Lease.BoundarySeq.Valid || finalLoaded.Lease.BoundarySeq.Int64 != 10 ||
		finalLoaded.Lease.Returned != 40 || finalLoaded.Lease.Allocation != 990 {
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
	cases := []struct {
		name       string
		appliedSeq int64
	}{
		{name: "highest equals applied_seq and gap_seq", appliedSeq: 3},
		{name: "highest below applied_seq and at gap_seq", appliedSeq: 4},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			lease, grantedAt, archive, skew := baseRefillCase(t)
			lease.AppliedSeq = tc.appliedSeq
			ms := newRefillMemStore()
			ms.addRefillLease(lease, grantedAt)

			declined := errors.New("operator declined")
			confirmCalls := 0
			_, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
				confirmCalls++
				return declined
			})
			if !errors.Is(err, declined) {
				t.Fatalf("declined confirm error = %v, want %v", err, declined)
			}
			if confirmCalls != 1 {
				t.Fatalf("declined confirm called %d times, want 1", confirmCalls)
			}
			if len(ms.getCommits()) != 0 {
				t.Fatalf("commits after declined confirm = %d, want 0", len(ms.getCommits()))
			}
			snap, _, _, _ := ms.snapshot(lease.Ref)
			if snap != lease || !snap.GapSeq.Valid || snap.BoundarySeq.Valid {
				t.Fatalf("lease changed after declined confirm: %+v", snap)
			}

			confirmCalls = 0
			res, err := Refill(context.Background(), ms, lease.Ref, archive, skew, func(context.Context) error {
				confirmCalls++
				return nil
			})
			if err != nil {
				t.Fatalf("Refill: %v", err)
			}
			if confirmCalls != 1 {
				t.Fatalf("confirm called %d times, want 1", confirmCalls)
			}
			if res.FromSeq != 0 || res.ToSeq != 0 || res.Booked != 0 || res.Commits != 1 || res.Boundary.S != tc.appliedSeq {
				t.Fatalf("unexpected result: %+v", res)
			}
			snap, _, _, _ = ms.snapshot(lease.Ref)
			if snap.GapSeq.Valid || !snap.BoundarySeq.Valid || snap.BoundarySeq.Int64 != tc.appliedSeq {
				t.Fatalf("unexpected stored lease: %+v", snap)
			}
		})
	}
}

// TestRefillInputAndLoadErrors verifies input validation and Load/GrantedAt
// error propagation without writing any commit.
func TestRefillInputAndLoadErrors(t *testing.T) {
	lease, grantedAt, archive, skew := baseRefillCase(t)
	ms := newRefillMemStore()
	ms.addRefillLease(lease, grantedAt)
	if _, err := Refill(context.Background(), nil, lease.Ref, archive, skew, func(context.Context) error { return nil }); err == nil {
		t.Fatal("nil store accepted")
	}
	if _, err := Refill(context.Background(), ms, lease.Ref, archive, skew, nil); err == nil {
		t.Fatal("nil confirm accepted")
	}
	if _, err := Refill(context.Background(), ms, lease.Ref, archive, -time.Second, func(context.Context) error { return nil }); err == nil {
		t.Fatal("negative skew accepted")
	}
	// Verify zero commits occurred for any invalid input.
	if len(ms.getCommits()) != 0 {
		t.Fatalf("commits = %d, want 0", len(ms.getCommits()))
	}
	// Also test load error propagation.
	if _, err := Refill(context.Background(), ms, store.LeaseRef{Workspace: "ws-1", LeaseID: "missing"}, archive, skew, func(context.Context) error { return nil }); !errors.Is(err, store.ErrNoLease) {
		t.Fatalf("missing lease error = %v, want ErrNoLease", err)
	}
	// Also test GrantedAt error propagation (a store whose Load succeeds and GrantedAt fails).
	failingGranted := &errGrantedStore{RefillStore: ms, err: fmt.Errorf("granted_at read failed")}
	if _, err := Refill(context.Background(), failingGranted, lease.Ref, archive, skew, func(context.Context) error { return nil }); err == nil || !strings.Contains(err.Error(), "granted_at read failed") {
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

// TestTooOldLeaseStopsBeforeLostSettleAndRefillChargesIt proves the full rule
// on the real Spanner store: a lease 26 days old with an open hold, a settle
// that never arrived at the auditor, and ticks past its fence and reap
// deadline. Without the age rule, the auditor would store S below the lost
// settle, reap the hold at its earlier heartbeat, and close the lease; with
// it, nothing is booked or reaped, the lease stops at gap_seq = applied_seq+1,
// and a refill that finds the settle in the archive charges it.
func TestTooOldLeaseStopsBeforeLostSettleAndRefillChargesIt(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ws := storetest.UniqueID("ws-age-refill")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(grantee.Node, grantee.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(1000), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	cfg := store.Config{
		LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute,
		Allowance: 1_000_000, RequiredTier: 3,
	}
	s, err := store.New(shared, cfg)
	if err != nil {
		t.Fatal(err)
	}
	leaseID := store.NewLeaseID()
	ref := store.LeaseRef{Workspace: ws, LeaseID: leaseID}
	if got, err := s.Grant(ctx, store.GrantRequest{
		Workspace: ws, LeaseID: leaseID, Region: "us-central1", Owner: grantee,
		Amount: 200, KeyStatusVersion: 7,
	}); err != nil || got.Refused != "" {
		t.Fatalf("Grant: %+v %v", got, err)
	}

	// While the lease is young, commit heartbeat seq 1 for authorization a1
	// (estimate 50, running charge 10). Settle seq 2 (charge 45) was
	// acknowledged by the log and archived, but never reaches the auditor.
	hb1 := hb(1, "a1", 1, 10)
	hb1.Estimate = 50
	hb1.Lease = leaseID
	settle2 := settle(2, "a1", 45, 0)
	settle2.Estimate = 50
	settle2.Lease = leaseID

	var alerts1 []string
	var a1Mu sync.Mutex
	now := time.Now().UTC()
	recs := &fakeRecords{}
	rt1, err := New(Config{
		Store: s, Region: "us-central1", Skew: cfg.Skew, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: cfg.Grace, MaxLife: cfg.MaxLife, Records: recs, Wait: time.Second,
		Clock: func() time.Time { return now },
		Alert: func(lease, what string) {
			a1Mu.Lock()
			alerts1 = append(alerts1, lease+": "+what)
			a1Mu.Unlock()
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	dHB := on(t, ref, hb1)
	handleAll(rt1, dHB)
	round(rt1)
	if dHB.acked() != 1 {
		t.Fatalf("heartbeat seq 1 not acked: %d", dHB.acked())
	}

	if ok, _, err := s.OwnerMarkDraining(ctx, grantee, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}
	row, spannerNow, err := s.ReadLease(ctx, ref)
	if err != nil || !row.FenceTime.Valid {
		t.Fatalf("ReadLease after drain: %+v %v", row, err)
	}

	// Age the lease to 26 days old by Spanner's clock.
	agedGrant := spannerNow.Add(-26 * 24 * time.Hour).UTC().Truncate(time.Microsecond)
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    `UPDATE tr_lease SET granted_at = @g WHERE workspace_id = @w AND lease_id = @l`,
			Params: map[string]any{"w": ref.Workspace, "l": ref.LeaseID, "g": agedGrant},
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}

	// A fence tick and a later reap/close tick arrive while settle seq 2 is missing.
	fenceAt := row.FenceTime.Time.Add(cfg.Skew).UTC().Truncate(time.Microsecond)
	tickPub := fenceAt.Add(time.Second).UTC().Truncate(time.Microsecond)
	reapAt := row.Expiry.Add(cfg.MaxLife + cfg.Grace + time.Minute).UTC().Truncate(time.Microsecond)
	if d := hb1.Snapshot.Deadline.Add(cfg.Grace + time.Minute); d.After(reapAt) {
		reapAt = d.UTC().Truncate(time.Microsecond)
	}
	now = reapAt
	fenceTick := tick(10, fenceAt)
	fenceTick.Lease = leaseID
	reapTick := tick(11, reapAt)
	reapTick.Lease = leaseID

	dFence := on(t, ref, fenceTick)
	dFence.at = tickPub
	dReap := on(t, ref, reapTick)
	dReap.at = reapAt
	handleAll(rt1, dFence, dReap)
	if got := acks(dFence, dReap); !slices.Equal(got, []int{0, 0}) {
		t.Fatalf("ticks acked before StopForAge: %v", got)
	}
	round(rt1)

	if got := acks(dFence, dReap); !slices.Equal(got, []int{1, 1}) {
		t.Fatalf("ticks not acked after StopForAge: %v", got)
	}
	a1Mu.Lock()
	gotAlerts1 := slices.Clone(alerts1)
	a1Mu.Unlock()
	if len(gotAlerts1) != 1 || gotAlerts1[0] != leaseID+": "+AlertGap {
		t.Fatalf("member 1 alerts = %v, want one AlertGap", gotAlerts1)
	}

	// A second member seeing another reap/close tick leaves the lease alone.
	var alerts2 []string
	var a2Mu sync.Mutex
	rt2, err := New(Config{
		Store: s, Region: "us-central1", Skew: cfg.Skew, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: cfg.Grace, MaxLife: cfg.MaxLife, Records: recs, Wait: time.Second,
		Clock: func() time.Time { return reapAt.Add(cfg.Skew + time.Second) },
		Alert: func(lease, what string) {
			a2Mu.Lock()
			alerts2 = append(alerts2, lease+": "+what)
			a2Mu.Unlock()
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	lateTick := tick(12, reapAt.Add(cfg.Skew+time.Second))
	lateTick.Lease = leaseID
	dLate := on(t, ref, lateTick)
	handleAll(rt2, dLate)
	round(rt2)
	if dLate.acked() != 1 {
		t.Fatalf("member 2 did not ack tick on gap-stopped lease")
	}
	a2Mu.Lock()
	gotAlerts2 := slices.Clone(alerts2)
	a2Mu.Unlock()
	if len(gotAlerts2) != 1 || gotAlerts2[0] != leaseID+": "+AlertGap {
		t.Fatalf("member 2 alerts = %v, want one AlertGap", gotAlerts2)
	}

	// Verify nothing was booked, nothing was reaped, boundary_seq is unset, and gap_seq = 2.
	loaded, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if loaded.Lease.State != "draining" || loaded.Lease.AppliedSeq != 1 ||
		loaded.Lease.GapSeq != (spanner.NullInt64{Int64: 2, Valid: true}) ||
		loaded.Lease.BoundarySeq.Valid || loaded.Lease.Consumed != 0 ||
		loaded.Lease.FaultUsage != 0 || loaded.Lease.Returned != 0 {
		t.Fatalf("stopped lease state = %+v", loaded.Lease)
	}
	if len(loaded.Holds) != 1 || loaded.Holds[0].AuthorizationID != "a1" || len(loaded.Packs) != 0 {
		t.Fatalf("stopped lease holds=%+v packs=%+v", loaded.Holds, loaded.Packs)
	}
	drainRows, _, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil || len(drainRows) != 0 {
		t.Fatalf("drain rows after age stop = %+v (err=%v), want none", drainRows, err)
	}
	if pub := recs.published(); len(pub) != 0 {
		t.Fatalf("reap record published on age-stopped lease: %v", pub)
	}

	// Now refill finds seq 1 and the missing settle seq 2 in the archive and charges 45.
	archive := Archive{
		Messages: []ArchivedMessage{
			encodeMsg(t, leaseID, hb1, agedGrant.Add(time.Second)),
			encodeMsg(t, leaseID, settle2, agedGrant.Add(2*time.Second)),
			encodeMsg(t, leaseID, fenceTick, tickPub),
		},
		SampledAt:     tickPub.Add(RefillTickMargin + time.Minute),
		OldestUnacked: 30 * time.Second,
	}
	res, err := Refill(ctx, s, ref, archive, cfg.Skew, func(context.Context) error { return nil })
	if err != nil {
		t.Fatalf("Refill: %v", err)
	}
	if res.FromSeq != 2 || res.ToSeq != 2 || res.Boundary.S != 2 || res.Booked != 1 || res.Winners != 1 || res.Commits != 1 {
		t.Fatalf("Refill result = %+v", res)
	}

	afterRefill, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if afterRefill.Lease.GapSeq.Valid || afterRefill.Lease.BoundarySeq != (spanner.NullInt64{Int64: 2, Valid: true}) ||
		afterRefill.Lease.AppliedSeq != 2 || afterRefill.Lease.Consumed != 45 || len(afterRefill.Holds) != 0 {
		t.Fatalf("lease after refill = %+v holds=%+v", afterRefill.Lease, afterRefill.Holds)
	}
	if len(afterRefill.Packs) != 1 || len(afterRefill.Packs[0].Winners) != 1 ||
		afterRefill.Packs[0].Winners[0].AuthorizationID != "a1" ||
		afterRefill.Packs[0].Winners[0].Kind != "settle" ||
		afterRefill.Packs[0].Winners[0].Charge != 45 {
		t.Fatalf("winners after refill = %+v, want settle a1 charging 45", afterRefill.Packs)
	}
	for name, check := range map[string]func(context.Context, string) ([]string, error){
		"CheckIdentity":    s.CheckIdentity,
		"CheckWinners":     s.CheckWinners,
		"CheckBookedUsage": s.CheckBookedUsage,
	} {
		if problems, err := check(ctx, ws); err != nil || len(problems) > 0 {
			t.Fatalf("%s after refill: %v %v", name, problems, err)
		}
	}

	// Once S is stored, a 26-day-old lease still closes cleanly and releases the remaining 155.
	closeClock := reapAt
	rt3, err := New(Config{
		Store: s, Region: "us-central1", Skew: cfg.Skew, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: cfg.Grace, MaxLife: cfg.MaxLife, Records: recs, Wait: time.Second,
		Clock: func() time.Time { return closeClock },
	})
	if err != nil {
		t.Fatal(err)
	}
	closeT1 := tick(20, closeClock)
	closeT1.Lease = leaseID
	closeT2 := tick(21, closeClock.Add(cfg.Skew+time.Second))
	closeT2.Lease = leaseID
	handleAll(rt3, on(t, ref, closeT1))
	closeClock = closeClock.Add(cfg.Skew + time.Second)
	handleAll(rt3, on(t, ref, closeT2))
	round(rt3)
	closed, err := s.Load(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if closed.Lease.State != "closed" || closed.Lease.Consumed != 45 || closed.Lease.Returned != 155 {
		t.Fatalf("lease after close = %+v, want closed consumed=45 returned=155", closed.Lease)
	}
	if problems, err := s.CheckIdentity(ctx, ws); err != nil || len(problems) > 0 {
		t.Fatalf("CheckIdentity after close: %v %v", problems, err)
	}
}
