package auditor

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	// RefillRetention is how long Pub/Sub retains messages on the settle log's
	// subscriptions (design section 4.8, Retention).
	RefillRetention = 31 * 24 * time.Hour
	// RefillRetentionMargin covers clock differences between Spanner, Pub/Sub
	// retention, and the lag sample when checking that no message has expired.
	RefillRetentionMargin = time.Hour
	// RefillTickMargin covers clock differences among Pub/Sub's servers and
	// the whole seconds that the archive lag metric counts in.
	RefillTickMargin = 5 * time.Minute
)

// RefillStore is what Refill reads and writes in Spanner. *store.Store
// implements it.
type RefillStore interface {
	Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error)
	GrantedAt(ctx context.Context, ref store.LeaseRef) (time.Time, bool, error)
	Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error)
}

// ArchivedMessage is one message held by the archive for the lease's ordering
// key, in any order, copies included.
type ArchivedMessage struct {
	Data      []byte
	Published time.Time
}

// Archive is the messages read from the archive for one lease together with
// the archive subscription's lag sample.
type Archive struct {
	Messages      []ArchivedMessage
	SampledAt     time.Time
	OldestUnacked time.Duration
}

// RefillResult reports what one refill run applied and committed.
type RefillResult struct {
	FromSeq    int64
	ToSeq      int64
	Boundary   store.Boundary
	TickNumber int64
	Booked     int
	Winners    int
	Commits    int
}

// Actionable refill errors for each completeness check and commit failure.
var (
	ErrRefillNoGap             = errors.New("auditor: refill: lease is not stopped at a gap")
	ErrRefillNotDraining       = errors.New("auditor: refill: lease is not draining; revoke it and wait for it to drain before refilling")
	ErrRefillHasBoundary       = errors.New("auditor: refill: lease already has stored boundary S and cannot be refilled")
	ErrRefillNoGrantedAt       = errors.New("auditor: refill: lease has no granted_at timestamp and cannot be checked against retention")
	ErrRefillNoSample          = errors.New("auditor: refill: archive subscription lag sample is missing or invalid")
	ErrRefillExpired           = errors.New("auditor: refill: sample is not within 31 days less retention margin after granted_at")
	ErrRefillUndecodable       = errors.New("auditor: refill: archive contains a message that cannot be decoded")
	ErrRefillWrongLease        = errors.New("auditor: refill: archive contains a message for another lease")
	ErrRefillConflictingCopy   = errors.New("auditor: refill: archive contains conflicting copies of an owner sequence number")
	ErrRefillNoFenceTick       = errors.New("auditor: refill: archive has no qualifying fence tick past F plus skew and stored last tick")
	ErrRefillArchiveIncomplete = errors.New("auditor: refill: archive subscription has not caught up past the chosen fence tick")
	ErrRefillBelowGap          = errors.New("auditor: refill: archive highest sequence number is below gap_seq")
	ErrRefillMissingRecord     = errors.New("auditor: refill: archive is missing an owner sequence number above applied_seq")
	ErrRefillChanged           = errors.New("auditor: refill: lease changed before commit; run refill again")
	ErrRefillCommitUnknown     = errors.New("auditor: refill: commit failed; whether it was taken is not known, and running refill again finds out")
)

type refillLimits struct {
	maxPackBytes       int
	maxPackCellBytes   int
	maxCommitBytes     int
	maxCommitMutations int
	applyTick          func(*Lease, record.Record, time.Time) (Outcome, error)
}

type archivedOwner struct {
	rec       record.Record
	data      []byte
	published time.Time
}

type archivedTick struct {
	rec       record.Record
	data      []byte
	published time.Time
}

func tickBefore(a, b archivedTick) bool {
	if !a.published.Equal(b.published) {
		return a.published.Before(b.published)
	}
	if a.rec.TickNumber != b.rec.TickNumber {
		return a.rec.TickNumber < b.rec.TickNumber
	}
	if !a.rec.TickAt.Equal(b.rec.TickAt) {
		return a.rec.TickAt.Before(b.rec.TickAt)
	}
	return bytes.Compare(a.data, b.data) < 0
}

// Refill replays a gap-stopped draining lease from its archive messages using
// the member's own rules, confirms with the caller before writing, and commits
// with Gap set until the final commit stores S and clears gap_seq together.
func Refill(ctx context.Context, s RefillStore, ref store.LeaseRef, archive Archive,
	skew time.Duration, confirm func(context.Context) error) (RefillResult, error) {
	return refill(ctx, s, ref, archive, skew, confirm, refillLimits{})
}

func refill(ctx context.Context, s RefillStore, ref store.LeaseRef, archive Archive,
	skew time.Duration, confirm func(context.Context) error, limits refillLimits) (RefillResult, error) {
	if s == nil {
		return RefillResult{}, errors.New("auditor: refill: store is required")
	}
	if ref.Workspace == "" || ref.LeaseID == "" {
		return RefillResult{}, errors.New("auditor: refill: lease ref needs workspace and lease ID")
	}
	if skew < 0 {
		return RefillResult{}, errors.New("auditor: refill: skew cannot be negative")
	}
	if confirm == nil {
		return RefillResult{}, errors.New("auditor: refill: confirmation callback is required")
	}

	loaded, err := s.Load(ctx, ref)
	if err != nil {
		return RefillResult{}, fmt.Errorf("auditor: refill: load lease: %w", err)
	}
	if !loaded.Lease.GapSeq.Valid {
		return RefillResult{}, ErrRefillNoGap
	}
	if loaded.Lease.State != "draining" || !loaded.Lease.FenceTime.Valid {
		return RefillResult{}, fmt.Errorf("%w (state is %s)", ErrRefillNotDraining, loaded.Lease.State)
	}
	if loaded.Lease.BoundarySeq.Valid {
		return RefillResult{}, fmt.Errorf("%w (S=%d)", ErrRefillHasBoundary, loaded.Lease.BoundarySeq.Int64)
	}
	lease, err := Load(ref, loaded, skew)
	if err != nil {
		return RefillResult{}, fmt.Errorf("auditor: refill: load member state: %w", err)
	}
	if limits.maxPackCellBytes > 0 {
		if err := lease.setMaxPackCellBytes(limits.maxPackCellBytes); err != nil {
			return RefillResult{}, err
		}
	}
	if limits.maxPackBytes > 0 {
		if err := lease.setMaxPackBytes(limits.maxPackBytes); err != nil {
			return RefillResult{}, err
		}
	}
	if limits.maxCommitBytes > 0 {
		if err := lease.setMaxCommitBytes(limits.maxCommitBytes); err != nil {
			return RefillResult{}, err
		}
	}
	if limits.maxCommitMutations > 0 {
		if err := lease.setMaxCommitMutations(limits.maxCommitMutations); err != nil {
			return RefillResult{}, err
		}
	}

	grantedAt, ok, err := s.GrantedAt(ctx, ref)
	if err != nil {
		return RefillResult{}, fmt.Errorf("auditor: refill: read granted_at: %w", err)
	}
	if !ok {
		return RefillResult{}, ErrRefillNoGrantedAt
	}
	if archive.SampledAt.IsZero() || archive.SampledAt.Before(grantedAt) || archive.OldestUnacked < 0 {
		return RefillResult{}, ErrRefillNoSample
	}
	retentionLimit := grantedAt.Add(RefillRetention - RefillRetentionMargin)
	if !archive.SampledAt.Before(retentionLimit) {
		return RefillResult{}, fmt.Errorf("%w: sampled at %s, limit is %s",
			ErrRefillExpired, archive.SampledAt.UTC().Format(time.RFC3339Nano),
			retentionLimit.UTC().Format(time.RFC3339Nano))
	}

	applied := loaded.Lease.AppliedSeq
	gap := loaded.Lease.GapSeq.Int64
	fenceCutoff := loaded.Lease.FenceTime.Time.Add(skew)
	bySeq := map[int64]archivedOwner{}
	var highest int64
	hasOwner := false
	var chosenTick *archivedTick

	for i, msg := range archive.Messages {
		r, err := record.Decode(msg.Data)
		if err != nil {
			return RefillResult{}, fmt.Errorf("%w: message %d: %v", ErrRefillUndecodable, i, err)
		}
		if r.Lease != ref.LeaseID {
			return RefillResult{}, fmt.Errorf("%w: message %d names lease %q, want %q",
				ErrRefillWrongLease, i, r.Lease, ref.LeaseID)
		}
		if r.Kind == record.Tick {
			if !r.TickAt.Before(fenceCutoff) && r.TickNumber > loaded.Lease.LastTick && !msg.Published.IsZero() {
				cand := archivedTick{rec: r, data: msg.Data, published: msg.Published.UTC()}
				if chosenTick == nil || tickBefore(cand, *chosenTick) {
					chosenTick = &cand
				}
			}
			continue
		}
		if prev, exists := bySeq[r.Seq]; exists {
			if !bytes.Equal(prev.data, msg.Data) {
				return RefillResult{}, fmt.Errorf("%w: sequence %d", ErrRefillConflictingCopy, r.Seq)
			}
			continue
		}
		bySeq[r.Seq] = archivedOwner{rec: r, data: msg.Data, published: msg.Published.UTC()}
		if !hasOwner || r.Seq > highest {
			highest = r.Seq
			hasOwner = true
		}
	}

	if chosenTick == nil {
		return RefillResult{}, fmt.Errorf("%w: need TickAt >= %s and TickNumber > %d",
			ErrRefillNoFenceTick, fenceCutoff.UTC().Format(time.RFC3339Nano), loaded.Lease.LastTick)
	}
	covered := archive.SampledAt.Add(-archive.OldestUnacked)
	need := chosenTick.published.Add(RefillTickMargin)
	if !covered.After(need) {
		return RefillResult{}, fmt.Errorf("%w: covered through %s, need after %s",
			ErrRefillArchiveIncomplete, covered.UTC().Format(time.RFC3339Nano),
			need.UTC().Format(time.RFC3339Nano))
	}
	if !hasOwner {
		return RefillResult{}, fmt.Errorf("%w: archive has no owner records, gap_seq is %d", ErrRefillBelowGap, gap)
	}
	if highest < gap {
		return RefillResult{}, fmt.Errorf("%w: highest is %d, gap_seq is %d", ErrRefillBelowGap, highest, gap)
	}
	for seq := applied + 1; seq <= highest; seq++ {
		if _, ok := bySeq[seq]; !ok {
			return RefillResult{}, fmt.Errorf("%w: missing sequence %d (applied_seq %d, highest %d)",
				ErrRefillMissingRecord, seq, applied, highest)
		}
	}

	if err := confirm(ctx); err != nil {
		return RefillResult{}, fmt.Errorf("auditor: refill: confirmation failed: %w", err)
	}

	var result RefillResult
	committedSeq := applied
	commitOnce := func() error {
		req := lease.Request()
		g := gap
		req.Gap = &g
		results, commitTS, err := s.Commit(ctx, []store.CommitRequest{req})
		if err != nil {
			return fmt.Errorf("%w: %w", ErrRefillCommitUnknown, err)
		}
		if len(results) != 1 || commitTS.IsZero() || results[0].Ref != ref {
			return fmt.Errorf("%w: unexpected commit result", ErrRefillCommitUnknown)
		}
		got := results[0]
		if got.Refused != "" {
			return fmt.Errorf("%w (%s)", ErrRefillChanged, got.Refused)
		}
		if got.State != "draining" || got.NewVersion != req.ReadVersion+1 {
			return fmt.Errorf("%w: unexpected commit version or state", ErrRefillCommitUnknown)
		}
		if err := lease.Committed(got); err != nil {
			return fmt.Errorf("%w: %w", ErrRefillCommitUnknown, err)
		}
		if booked := int(req.AppliedSeq - committedSeq); booked > 0 {
			if result.FromSeq == 0 {
				result.FromSeq = committedSeq + 1
			}
			result.ToSeq = req.AppliedSeq
			result.Booked += booked
			committedSeq = req.AppliedSeq
		}
		result.Winners += len(req.Winners)
		result.Commits++
		if req.Boundary != nil {
			result.Boundary = *req.Boundary
			result.TickNumber = chosenTick.rec.TickNumber
		}
		return nil
	}

	for seq := applied + 1; seq <= highest; {
		item := bySeq[seq]
		out, err := lease.Apply(item.rec, item.published)
		if err != nil {
			return result, fmt.Errorf("auditor: refill: apply record %d: %w", seq, err)
		}
		switch out {
		case Applied:
			seq++
		case Full:
			if !lease.Dirty() {
				return result, fmt.Errorf("auditor: refill: record %d exceeds empty commit budget", seq)
			}
			if err := commitOnce(); err != nil {
				return result, err
			}
		default:
			return result, fmt.Errorf("auditor: refill: unexpected apply outcome %d for record %d", out, seq)
		}
	}

	applyTick := (*Lease).Apply
	if limits.applyTick != nil {
		applyTick = limits.applyTick
	}
	for {
		out, err := applyTick(lease, chosenTick.rec, chosenTick.published)
		if err != nil {
			return result, fmt.Errorf("auditor: refill: apply fence tick %d: %w", chosenTick.rec.TickNumber, err)
		}
		switch out {
		case Applied:
		case Full:
			if !lease.Dirty() {
				return result, fmt.Errorf("auditor: refill: fence tick %d exceeds empty commit budget", chosenTick.rec.TickNumber)
			}
			if err := commitOnce(); err != nil {
				return result, err
			}
			continue
		default:
			return result, fmt.Errorf("auditor: refill: unexpected apply outcome %d for fence tick %d", out, chosenTick.rec.TickNumber)
		}
		break
	}

	if lease.Request().Boundary == nil {
		return result, errors.New("auditor: refill: fence tick did not set boundary S")
	}
	if err := commitOnce(); err != nil {
		return result, err
	}
	return result, nil
}
