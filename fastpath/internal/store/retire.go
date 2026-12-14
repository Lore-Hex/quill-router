package store

import (
	"context"
	"errors"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
)

const (
	authByLeaseIndex       = "tr_gateway_authorization_by_lease"
	leaseByRetirementIndex = "tr_lease_by_retirement"
)

// scanUnretiredSQL lists closed leases not yet retired through
// tr_lease_by_retirement in key order, bounded per call.
const scanUnretiredSQL = `SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=` + leaseByRetirementIndex + `}
 WHERE state = 'closed' AND retire_at IS NULL
   AND (workspace_id > @w OR (workspace_id = @w AND lease_id > @l))
 ORDER BY workspace_id, lease_id LIMIT @limit`

// openRowForLease reports whether any unsettled authorization row names the
// lease, and if so returns one such row's authorization id
// (docs/design/fast-admission-terminals.md, section 4.1). It reads
// tr_gateway_authorization_by_lease by the key prefix (lease_id, false) with
// a limit of one, which needs no emulator-only hint and reads only the index.
func openRowForLease(ctx context.Context, txn rowReader, leaseID, operation string) (string, bool, error) {
	var authID string
	found := false
	err := txn.ReadWithOptions(ctx, "tr_gateway_authorization", spanner.Key{leaseID, false}.AsPrefix(),
		[]string{"authorization_id"}, &spanner.ReadOptions{
			Index:      authByLeaseIndex,
			Limit:      1,
			RequestTag: tag(operation),
		}).Do(func(row *spanner.Row) error {
		found = true
		return row.Column(0, &authID)
	})
	if err != nil {
		return "", false, err
	}
	return authID, found, nil
}

// ScanUnretired finds up to limit closed leases not yet retired past after,
// in key order, through tr_lease_by_retirement (section 4.1). The zero
// LeaseRef starts from the first.
func (s *Store) ScanUnretired(ctx context.Context, after LeaseRef, limit int) ([]LeaseRef, error) {
	if limit < 1 {
		return nil, errors.New("store: limit must be positive")
	}
	ro := s.client.Single()
	defer ro.Close()
	var out []LeaseRef
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL:    scanUnretiredSQL,
		Params: map[string]any{"w": after.Workspace, "l": after.LeaseID, "limit": int64(limit)},
	}, spanner.QueryOptions{RequestTag: tag("scan-unretired")}).Do(func(row *spanner.Row) error {
		var r LeaseRef
		if err := row.Columns(&r.Workspace, &r.LeaseID); err != nil {
			return err
		}
		out = append(out, r)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// RetireOutcome is what RetireLease did to a lease.
type RetireOutcome string

const (
	// RetireRetired means the transaction set retire_at on the lease.
	RetireRetired RetireOutcome = "retired"
	// RetirePendingPack means the lease still has a pack whose work is not done.
	RetirePendingPack RetireOutcome = "pending_pack"
	// RetireOpenRow means an unsettled authorization row still names the lease.
	RetireOpenRow RetireOutcome = "open_row"
	// RetireNotEligible means the lease is gone, not closed, or already retired.
	RetireNotEligible RetireOutcome = "not_eligible"
)

// RetireResult is RetireLease's outcome: whether the lease was retired or
// why it was left, with the authorization id of an open row that keeps it
// and when the lease closed (UTC) when left, or the retirement commit
// timestamp when retired.
type RetireResult struct {
	Outcome             RetireOutcome
	OpenAuthorizationID string
	ClosedAt            time.Time
	CommitTS            time.Time
}

// RetireLease retires one closed lease in a transaction of its own once it
// has checked again, in that transaction, that the lease is still closed and
// not retired, that none of its packs is pending, and that no open
// authorization row names it (section 4.1). Writing retire_at after the
// open-row seek orders the retirement against a leased insert that reads
// retire_at first.
func (s *Store) RetireLease(ctx context.Context, ref LeaseRef) (RetireResult, error) {
	var out RetireResult
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = RetireResult{}
		if s.retireAttempt != nil {
			if err := s.retireAttempt(); err != nil {
				return err
			}
		}
		row, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(),
			[]string{"state", "retire_at", "closed_at"},
			&spanner.ReadOptions{RequestTag: tag("retire")})
		if spanner.ErrCode(err) == codes.NotFound {
			out.Outcome = RetireNotEligible
			return nil
		}
		if err != nil {
			return err
		}
		var state string
		var retireAt, closedAt spanner.NullTime
		if err := row.Columns(&state, &retireAt, &closedAt); err != nil {
			return err
		}
		if state != "closed" || retireAt.Valid {
			out.Outcome = RetireNotEligible
			return nil
		}
		hasPending := false
		err = txn.QueryWithOptions(ctx, spanner.Statement{
			SQL: `SELECT 1 FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}
			       WHERE work_done_at IS NULL AND workspace_id = @w AND lease_id = @l
			       LIMIT 1`,
			Params: ref.params(),
		}, spanner.QueryOptions{RequestTag: tag("retire")}).Do(func(*spanner.Row) error {
			hasPending = true
			return nil
		})
		if err != nil {
			return err
		}
		if hasPending {
			out.Outcome = RetirePendingPack
			out.ClosedAt = closedAt.Time.UTC()
			return nil
		}
		authID, open, err := openRowForLease(ctx, txn, ref.LeaseID, "retire")
		if err != nil {
			return err
		}
		if open {
			out.Outcome = RetireOpenRow
			out.OpenAuthorizationID = authID
			out.ClosedAt = closedAt.Time.UTC()
			return nil
		}
		if s.retireChecked != nil {
			if err := s.retireChecked(); err != nil {
				return err
			}
		}
		n, err := txn.UpdateWithOptions(ctx, spanner.Statement{SQL: retireLease, Params: ref.params()},
			spanner.QueryOptions{RequestTag: tag("retire")})
		if err != nil {
			return err
		}
		if n != 1 {
			out.Outcome = RetireNotEligible
			return nil
		}
		out.Outcome = RetireRetired
		return nil
	}, spanner.TransactionOptions{TransactionTag: tag("retire")})
	if err != nil {
		return RetireResult{}, err
	}
	if out.Outcome == RetireRetired {
		out.CommitTS = resp.CommitTs.UTC()
	}
	return out, nil
}
