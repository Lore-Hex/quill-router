package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/iterator"
)

// MaxCompareBatch bounds the keys one batched compare read takes at once.
const MaxCompareBatch = 500

// maxDonePackBytes is the pack bytes after which DonePacks ends a page early,
// so that a page of large packs holds no more than this and one pack. It is a
// variable for the tests.
var maxDonePackBytes = 8 << 20

// DonePackCursor names the last pack returned by DonePacks so the next page
// resumes strictly after it in tr_lease_winners_by_work index order:
// (work_done_at, workspace_id, lease_id, commit_version).
type DonePackCursor struct {
	WorkDoneAt    time.Time
	Ref           LeaseRef
	CommitVersion int64
}

// DonePack is one finished pack within a compare window, with its winners
// decoded via decodePackStrict.
type DonePack struct {
	Ref           LeaseRef
	CommitVersion int64
	WorkDoneAt    time.Time
	Winners       []Winner
}

// CompareAuthRow is the subset of tr_gateway_authorization columns the record
// comparer checks, read by primary key (authorization_id). Left out is what no
// record says: when the row may be deleted, its stream's heartbeats, and the
// columns of the spend leases before these, which Python no longer writes.
type CompareAuthRow struct {
	AuthorizationID           string
	WorkspaceID               string
	KeyHash                   string
	ReservationID             spanner.NullString
	LeaseID                   spanner.NullString
	ModelID                   string
	Provider                  string
	UsageType                 string
	EstimatedMicrodollars     int64
	CreatedAt                 time.Time
	Settled                   bool
	IdempotencyFingerprint    spanner.NullString
	PricingSnapshot           spanner.NullString
	FinalizationOutcome       spanner.NullString
	FinalizedCostMicrodollars spanner.NullInt64
	GatewayRequestID          spanner.NullString
	StageDBootKid             spanner.NullString
	InvocationNonce           spanner.NullString
	FinalizedGenerationID     spanner.NullString
	ZeroReapAt                spanner.NullTime
	Payload                   spanner.NullString
	// Marked is whether the auditor, and not Python, writes the rows of its
	// settle (section 4.4). The comparer holds both to the same.
	Marked bool
}

// CompareReservationRow is the subset of tr_reservation columns the record
// comparer checks, read by primary key (reservation_id). Left out is what no
// record says: the shards, which hold nothing for a leased request, and when
// the row was made, expires and may be deleted.
type CompareReservationRow struct {
	ReservationID          string
	AuthorizationID        spanner.NullString
	WorkspaceID            spanner.NullString
	KeyHash                spanner.NullString
	IdempotencyScope       spanner.NullString
	IdempotencyFingerprint spanner.NullString
	CreditReservedMicro    spanner.NullInt64
	KeyReservedMicro       spanner.NullInt64
	HoldUsageType          spanner.NullString
	Settled                bool
	ActualMicro            spanner.NullInt64
	SettledUsageType       spanner.NullString
}

// CompareGenerationRow is the subset of tr_generation columns the record
// comparer checks, read by primary key (generation_id).
type CompareGenerationRow struct {
	GenerationID string
	WorkspaceID  string
	KeyHash      string
	CreatedAt    time.Time
	Payload      string
}

// donePacksFirstSQL reads the first page of finished packs in [start, end) by
// seeking index tr_lease_winners_by_work on (work_done_at), ordered by the
// index key plus primary key (work_done_at, workspace_id, lease_id,
// commit_version). Only the LIMIT rows back-join to tr_lease_winners for pack
// and winner_count, which the index does not store.
const donePacksFirstSQL = `SELECT workspace_id, lease_id, commit_version, work_done_at, pack, winner_count
  FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}
 WHERE work_done_at >= @start AND work_done_at < @end
 ORDER BY work_done_at, workspace_id, lease_id, commit_version
 LIMIT @limit`

// donePacksAfterSQL reads the next page of finished packs strictly after the
// cursor within [start, end) by seeking index tr_lease_winners_by_work from
// @after_at up to @end, ordered by (work_done_at, workspace_id, lease_id,
// commit_version). Only the LIMIT rows back-join to tr_lease_winners.
const donePacksAfterSQL = `SELECT workspace_id, lease_id, commit_version, work_done_at, pack, winner_count
  FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}
 WHERE work_done_at >= @after_at AND work_done_at < @end
   AND (work_done_at > @after_at
     OR workspace_id > @w
     OR (workspace_id = @w AND (lease_id > @l OR (lease_id = @l AND commit_version > @v))))
 ORDER BY work_done_at, workspace_id, lease_id, commit_version
 LIMIT @limit`

// DonePacks reads up to limit finished packs whose work_done_at lies in
// [start, end), strictly after after (or from the beginning when after is nil),
// and reports whether there can be more: a page ends at limit or past
// maxDonePackBytes. A page that fails gives the packs read before it did. It is
// one strong single-use read at low priority through
// tr_lease_winners_by_work. Strong reads keep paging monotonic across pages
// (unlike max-staleness reads, which can pick an older replica on a later page)
// and preserve the comparer's full ten-minute delay without taking locks.
func (s *Store) DonePacks(ctx context.Context, start, end time.Time, after *DonePackCursor, limit int) (packs []DonePack, more bool, err error) {
	if limit < 1 {
		return nil, false, errors.New("store: limit must be positive")
	}
	if start.IsZero() || !end.After(start) {
		return nil, false, errors.New("store: done-packs window needs a non-zero start before end")
	}
	start, end = start.UTC(), end.UTC()
	var stmt spanner.Statement
	if after == nil {
		stmt = spanner.Statement{
			SQL:    donePacksFirstSQL,
			Params: map[string]any{"start": start, "end": end, "limit": int64(limit)},
		}
	} else {
		afterAt := after.WorkDoneAt.UTC()
		if afterAt.Before(start) || !afterAt.Before(end) {
			return nil, false, errors.New("store: done-packs cursor lies outside the window")
		}
		stmt = spanner.Statement{
			SQL: donePacksAfterSQL,
			Params: map[string]any{
				"after_at": afterAt,
				"end":      end,
				"w":        after.Ref.Workspace,
				"l":        after.Ref.LeaseID,
				"v":        after.CommitVersion,
				"limit":    int64(limit),
			},
		}
	}
	ro := s.client.Single()
	defer ro.Close()
	rows := ro.QueryWithOptions(ctx, stmt, lowPriority("compare-packs"))
	defer rows.Stop()
	for size := 0; size < maxDonePackBytes; {
		row, err := rows.Next()
		if errors.Is(err, iterator.Done) {
			return packs, len(packs) == limit, nil
		}
		if err != nil {
			return packs, false, err
		}
		var p DonePack
		var body []byte
		var winnerCount int64
		if err := row.Columns(&p.Ref.Workspace, &p.Ref.LeaseID, &p.CommitVersion, &p.WorkDoneAt, &body, &winnerCount); err != nil {
			return packs, false, err
		}
		p.WorkDoneAt = p.WorkDoneAt.UTC()
		if p.Winners, err = decodePackStrict(body, winnerCount); err != nil {
			return packs, false, fmt.Errorf("store: pack %d of %v: %w", p.CommitVersion, p.Ref, err)
		}
		won := make(map[string]bool, len(p.Winners))
		for _, w := range p.Winners {
			if won[w.AuthorizationID] {
				return packs, false, fmt.Errorf("store: pack %d of %v decides an authorization twice", p.CommitVersion, p.Ref)
			}
			won[w.AuthorizationID] = true
		}
		packs = append(packs, p)
		size += len(body)
	}
	return packs, true, nil
}

// stringKeySet deduplicates single-column string keys for a batch primary-key
// read.
func stringKeySet(ids []string) spanner.KeySet {
	seen := make(map[string]bool, len(ids))
	set := make([]spanner.KeySet, 0, len(ids))
	for _, id := range ids {
		if seen[id] {
			continue
		}
		seen[id] = true
		set = append(set, spanner.Key{id})
	}
	return spanner.KeySets(set...)
}

// ReadLeaseRecords reads up to MaxCompareBatch tr_lease_record rows of kind
// "generation" by primary key (authorization_id, kind) in one strong
// single-use read at low priority. Absent keys are omitted from the returned
// map, which is keyed by the lease's authorization_id.
func (s *Store) ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string]LeaseRecord, error) {
	if len(authIDs) > MaxCompareBatch {
		return nil, fmt.Errorf("store: %d lease records read at once, past %d", len(authIDs), MaxCompareBatch)
	}
	if len(authIDs) == 0 {
		return nil, nil
	}
	seen := make(map[string]bool, len(authIDs))
	set := make([]spanner.KeySet, 0, len(authIDs))
	for _, id := range authIDs {
		if seen[id] {
			continue
		}
		seen[id] = true
		set = append(set, spanner.Key{id, "generation"})
	}
	ro := s.client.Single()
	defer ro.Close()
	out := make(map[string]LeaseRecord, len(set))
	// Primary key read on tr_lease_record (authorization_id, kind).
	err := ro.ReadWithOptions(ctx, "tr_lease_record", spanner.KeySets(set...),
		[]string{"authorization_id", "kind", "workspace_id", "lease_id", "outcome", "cost", "winner_digest",
			"boot_binding", "body"}, lowPriorityRead("compare-record")).Do(func(row *spanner.Row) error {
		var r LeaseRecord
		if err := row.Columns(&r.AuthorizationID, &r.Kind, &r.Ref.Workspace, &r.Ref.LeaseID, &r.Outcome, &r.Cost,
			&r.WinnerDigest, &r.BootBinding, &r.Body); err != nil {
			return err
		}
		out[r.AuthorizationID] = r
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// ReadCompareAuthorizations reads up to MaxCompareBatch
// tr_gateway_authorization rows by primary key (authorization_id) in one strong
// single-use read at low priority. Absent keys are omitted.
func (s *Store) ReadCompareAuthorizations(ctx context.Context, ids []string) (map[string]CompareAuthRow, error) {
	return s.readAuthorizations(ctx, ids, lowPriorityRead("compare-auth"))
}

// ReadSettleAuthorizations reads as ReadCompareAuthorizations does, for the
// settle writer, whose rows a customer waits to see.
func (s *Store) ReadSettleAuthorizations(ctx context.Context, ids []string) (map[string]CompareAuthRow, error) {
	return s.readAuthorizations(ctx, ids, &spanner.ReadOptions{RequestTag: tag("settle-auth")})
}

func (s *Store) readAuthorizations(ctx context.Context, ids []string, opts *spanner.ReadOptions) (map[string]CompareAuthRow, error) {
	if len(ids) > MaxCompareBatch {
		return nil, fmt.Errorf("store: %d authorizations read at once, past %d", len(ids), MaxCompareBatch)
	}
	if len(ids) == 0 {
		return nil, nil
	}
	ro := s.client.Single()
	defer ro.Close()
	out := make(map[string]CompareAuthRow, len(ids))
	// Primary key read on tr_gateway_authorization (authorization_id).
	err := ro.ReadWithOptions(ctx, "tr_gateway_authorization", stringKeySet(ids),
		[]string{"authorization_id", "workspace_id", "key_hash", "reservation_id", "lease_id", "model_id", "provider",
			"usage_type", "estimated_microdollars", "created_at", "settled", "idempotency_fingerprint",
			"pricing_snapshot", "finalization_outcome", "finalized_cost_microdollars", "gateway_request_id",
			"stage_d_boot_kid", "invocation_nonce", "finalized_generation_id", "zero_reap_at", "payload", "lease_mark"},
		opts).Do(func(row *spanner.Row) error {
		var r CompareAuthRow
		var mark spanner.NullString
		if err := row.Columns(&r.AuthorizationID, &r.WorkspaceID, &r.KeyHash, &r.ReservationID, &r.LeaseID, &r.ModelID,
			&r.Provider, &r.UsageType, &r.EstimatedMicrodollars, &r.CreatedAt, &r.Settled, &r.IdempotencyFingerprint,
			&r.PricingSnapshot, &r.FinalizationOutcome, &r.FinalizedCostMicrodollars, &r.GatewayRequestID,
			&r.StageDBootKid, &r.InvocationNonce, &r.FinalizedGenerationID, &r.ZeroReapAt, &r.Payload, &mark); err != nil {
			return err
		}
		r.CreatedAt, r.Marked = r.CreatedAt.UTC(), mark.Valid
		out[r.AuthorizationID] = r
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// ReadCompareReservations reads up to MaxCompareBatch tr_reservation rows by
// primary key (reservation_id) in one strong single-use read at low priority.
// Absent keys are omitted.
func (s *Store) ReadCompareReservations(ctx context.Context, ids []string) (map[string]CompareReservationRow, error) {
	return s.readReservations(ctx, ids, lowPriorityRead("compare-res"))
}

// ReadSettleReservations reads as ReadCompareReservations does, for the settle
// writer.
func (s *Store) ReadSettleReservations(ctx context.Context, ids []string) (map[string]CompareReservationRow, error) {
	return s.readReservations(ctx, ids, &spanner.ReadOptions{RequestTag: tag("settle-res")})
}

func (s *Store) readReservations(ctx context.Context, ids []string, opts *spanner.ReadOptions) (map[string]CompareReservationRow, error) {
	if len(ids) > MaxCompareBatch {
		return nil, fmt.Errorf("store: %d reservations read at once, past %d", len(ids), MaxCompareBatch)
	}
	if len(ids) == 0 {
		return nil, nil
	}
	ro := s.client.Single()
	defer ro.Close()
	out := make(map[string]CompareReservationRow, len(ids))
	// Primary key read on tr_reservation (reservation_id).
	err := ro.ReadWithOptions(ctx, "tr_reservation", stringKeySet(ids),
		[]string{"reservation_id", "authorization_id", "workspace_id", "key_hash", "idempotency_scope",
			"idempotency_fingerprint", "credit_reserved_micro", "key_reserved_micro", "hold_usage_type", "settled",
			"actual_micro", "settled_usage_type"},
		opts).Do(func(row *spanner.Row) error {
		var r CompareReservationRow
		if err := row.Columns(&r.ReservationID, &r.AuthorizationID, &r.WorkspaceID, &r.KeyHash, &r.IdempotencyScope,
			&r.IdempotencyFingerprint, &r.CreditReservedMicro, &r.KeyReservedMicro, &r.HoldUsageType, &r.Settled,
			&r.ActualMicro, &r.SettledUsageType); err != nil {
			return err
		}
		out[r.ReservationID] = r
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// ReadCompareGenerations reads up to MaxCompareBatch tr_generation rows by
// primary key (generation_id) in one strong single-use read at low priority.
// Absent keys are omitted.
func (s *Store) ReadCompareGenerations(ctx context.Context, ids []string) (map[string]CompareGenerationRow, error) {
	return s.readGenerations(ctx, ids, lowPriorityRead("compare-gen"))
}

// ReadSettleGenerations reads as ReadCompareGenerations does, for the settle
// writer.
func (s *Store) ReadSettleGenerations(ctx context.Context, ids []string) (map[string]CompareGenerationRow, error) {
	return s.readGenerations(ctx, ids, &spanner.ReadOptions{RequestTag: tag("settle-gen")})
}

func (s *Store) readGenerations(ctx context.Context, ids []string, opts *spanner.ReadOptions) (map[string]CompareGenerationRow, error) {
	if len(ids) > MaxCompareBatch {
		return nil, fmt.Errorf("store: %d generations read at once, past %d", len(ids), MaxCompareBatch)
	}
	if len(ids) == 0 {
		return nil, nil
	}
	ro := s.client.Single()
	defer ro.Close()
	out := make(map[string]CompareGenerationRow, len(ids))
	// Primary key read on tr_generation (generation_id).
	err := ro.ReadWithOptions(ctx, "tr_generation", stringKeySet(ids),
		[]string{"generation_id", "workspace_id", "key_hash", "created_at", "payload"},
		opts).Do(func(row *spanner.Row) error {
		var r CompareGenerationRow
		if err := row.Columns(&r.GenerationID, &r.WorkspaceID, &r.KeyHash, &r.CreatedAt, &r.Payload); err != nil {
			return err
		}
		r.CreatedAt = r.CreatedAt.UTC()
		out[r.GenerationID] = r
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}
