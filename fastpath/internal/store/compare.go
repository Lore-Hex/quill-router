package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
)

// MaxCompareBatch bounds the keys one batched compare read takes at once.
const MaxCompareBatch = 500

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
// comparer checks, read by primary key (authorization_id).
type CompareAuthRow struct {
	AuthorizationID           string
	Settled                   bool
	FinalizationOutcome       spanner.NullString
	FinalizedCostMicrodollars spanner.NullInt64
	GatewayRequestID          spanner.NullString
	TerminalAt                spanner.NullTime
	Payload                   spanner.NullString
}

// CompareReservationRow is the subset of tr_reservation columns the record
// comparer checks, read by primary key (reservation_id).
type CompareReservationRow struct {
	ReservationID    string
	Settled          bool
	ActualMicro      spanner.NullInt64
	SettledUsageType spanner.NullString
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
// in one strong single-use read at low priority through
// tr_lease_winners_by_work. Strong reads keep paging monotonic across pages
// (unlike max-staleness reads, which can pick an older replica on a later page)
// and preserve the comparer's full ten-minute delay without taking locks.
func (s *Store) DonePacks(ctx context.Context, start, end time.Time, after *DonePackCursor, limit int) ([]DonePack, error) {
	if limit < 1 {
		return nil, errors.New("store: limit must be positive")
	}
	if start.IsZero() || !end.After(start) {
		return nil, errors.New("store: done-packs window needs a non-zero start before end")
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
			return nil, errors.New("store: done-packs cursor lies outside the window")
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
	var out []DonePack
	err := ro.QueryWithOptions(ctx, stmt, lowPriority("compare-packs")).Do(func(row *spanner.Row) error {
		var p DonePack
		var body []byte
		var winnerCount int64
		if err := row.Columns(&p.Ref.Workspace, &p.Ref.LeaseID, &p.CommitVersion, &p.WorkDoneAt, &body, &winnerCount); err != nil {
			return err
		}
		p.WorkDoneAt = p.WorkDoneAt.UTC()
		winners, err := decodePackStrict(body, winnerCount)
		if err != nil {
			return fmt.Errorf("store: pack %d of %v: %w", p.CommitVersion, p.Ref, err)
		}
		won := make(map[string]bool, len(winners))
		for _, w := range winners {
			if won[w.AuthorizationID] {
				return fmt.Errorf("store: pack %d of %v decides an authorization twice", p.CommitVersion, p.Ref)
			}
			won[w.AuthorizationID] = true
		}
		p.Winners = winners
		out = append(out, p)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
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
func (s *Store) ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string][]byte, error) {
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
	out := make(map[string][]byte, len(set))
	// Primary key read on tr_lease_record (authorization_id, kind).
	err := ro.ReadWithOptions(ctx, "tr_lease_record", spanner.KeySets(set...),
		[]string{"authorization_id", "body"}, lowPriorityRead("compare-record")).Do(func(row *spanner.Row) error {
		var authID string
		var body []byte
		if err := row.Columns(&authID, &body); err != nil {
			return err
		}
		out[authID] = body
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
		[]string{"authorization_id", "settled", "finalization_outcome", "finalized_cost_microdollars",
			"gateway_request_id", "terminal_at", "payload"},
		lowPriorityRead("compare-auth")).Do(func(row *spanner.Row) error {
		var r CompareAuthRow
		if err := row.Columns(&r.AuthorizationID, &r.Settled, &r.FinalizationOutcome,
			&r.FinalizedCostMicrodollars, &r.GatewayRequestID, &r.TerminalAt, &r.Payload); err != nil {
			return err
		}
		if r.TerminalAt.Valid {
			r.TerminalAt.Time = r.TerminalAt.Time.UTC()
		}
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
		[]string{"reservation_id", "settled", "actual_micro", "settled_usage_type"},
		lowPriorityRead("compare-res")).Do(func(row *spanner.Row) error {
		var r CompareReservationRow
		if err := row.Columns(&r.ReservationID, &r.Settled, &r.ActualMicro, &r.SettledUsageType); err != nil {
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
		lowPriorityRead("compare-gen")).Do(func(row *spanner.Row) error {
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
