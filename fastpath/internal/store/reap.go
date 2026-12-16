package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
)

// Why a reap or a close is refused, beyond the version and the gap.
const (
	RefusedNotDraining Refusal = "the lease is not draining"
	RefusedNoBoundary  Refusal = "the lease's boundary S is not stored"
	RefusedTerminal    Refusal = "the authorization has a terminal in the drain log"
	RefusedNoHold      Refusal = "the authorization has no open hold"
	RefusedNotDue      Refusal = "the hold's deadline plus the grace has not passed"
	RefusedUndecided   Refusal = "a terminal in the drain log has no stored winner"
	RefusedHoldsOpen   Refusal = "the lease has open holds"
	RefusedRowsBeyond  Refusal = "the drain log has rows past the member's read"
	RefusedTooSoon     Refusal = "the lease's holds may not all have ended"
)

// ReapRow is the auditor's reap of an open hold of a draining lease (§4.8):
// the hold's latest snapshot's running charge, capped at its ceiling when it
// has one (zero when it has none), else at its estimate, the heartbeat
// record the charge came from, and the full record the auditor built and
// published for it (Digest, Money).
type ReapRow struct {
	AuthorizationID  string
	RecordID         string
	Charge           int64
	Estimate         int64
	Ceiling          int64
	SnapshotOwnerSeq int64
	Digest           []byte
	Money            []byte
}

// Reap appends a reap to a draining lease's drain log (§4.8), conditional on
// the version the member read, no gap, the lease draining with S stored, no
// terminal for the authorization in the drain log already, which then wins
// and leaves nothing to reap, and its hold stored and open: a stored winner
// takes its hold with it, and an authorization the lease never held has
// none. It is taken only at a tick past the hold's deadline plus
// Config.Grace, tick being the time of the tick the member applied, so no
// settle the hold may still have can lose to it. The reap is the hold's: its
// estimate and ceiling, and its latest snapshot's running charge capped at
// the ceiling, or at the estimate for a hold with none, from that
// snapshot's owner record, or nothing for a hold with no snapshot; another
// is an error. A charge above the estimate raises the lease's allocation,
// its first donor's and that shard's reservation by the difference, in the
// same transaction as the row, as an append's does (docs/design/
// fast-admission-streams.md section 12.2 item 3), and the row keeps it as
// its door_raise. It does not advance the version: the commit that applies
// the row books it. It returns the refusal, if any, and the row's commit.
func (s *Store) Reap(ctx context.Context, ref LeaseRef, readVersion int64, tick time.Time, r ReapRow) (Refusal, time.Time, error) {
	if r.AuthorizationID == "" || r.RecordID == "" || r.Estimate < 0 || r.Charge < 0 || r.SnapshotOwnerSeq < 0 ||
		(r.Ceiling != 0 && r.Ceiling <= r.Estimate) || r.Charge > max(r.Ceiling, r.Estimate) || len(r.Money) == 0 ||
		len(r.Digest) == 0 {
		return "", time.Time{}, errors.New("store: a reap names its authorization, its record and the record's digest, " +
			"and charges at most the hold's ceiling, or the hold for one with none")
	}
	var refused Refusal
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		refused = ""
		row, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(), []string{"commit_version", "state", "gap_seq", "boundary_seq"},
			&spanner.ReadOptions{RequestTag: tag("reap")})
		if errors.Is(err, spanner.ErrRowNotFound) {
			return fmt.Errorf("%w: %v", ErrNoLease, ref)
		}
		if err != nil {
			return err
		}
		var version int64
		var state string
		var gap, boundary spanner.NullInt64
		if err := row.Columns(&version, &state, &gap, &boundary); err != nil {
			return err
		}
		switch {
		case version != readVersion:
			refused = RefusedVersion
		case gap.Valid:
			refused = RefusedGap
		case state != "draining":
			refused = RefusedNotDraining
		case !boundary.Valid:
			refused = RefusedNoBoundary
		}
		if refused != "" {
			return nil
		}
		// A's rows in the drain log: reading their range takes the lock an
		// append for A would need, so a front door's terminal and this reap
		// cannot both land.
		params := ref.params()
		params["a"] = r.AuthorizationID
		found := false
		err = txn.QueryWithOptions(ctx, spanner.Statement{
			SQL:    `SELECT record_id FROM tr_lease_drain WHERE workspace_id = @w AND lease_id = @l AND authorization_id = @a LIMIT 1`,
			Params: params,
		}, spanner.QueryOptions{RequestTag: tag("reap")}).Do(func(*spanner.Row) error {
			found = true
			return nil
		})
		if err != nil {
			return err
		}
		if found {
			refused = RefusedTerminal
			return nil
		}
		var estimate int64
		var deadline time.Time
		var listed, hasHash, hasUsage, hasBasis bool
		var ceiling, running, seq, snapSeq spanner.NullInt64
		holdFound := false
		err = txn.QueryWithOptions(ctx, spanner.Statement{
			SQL: `SELECT estimate, ceiling, deadline, listed, running_charge, snapshot_owner_seq, snapshot_seq,
			             snapshot_hash IS NOT NULL, snapshot_usage IS NOT NULL, reap_basis IS NOT NULL
			        FROM tr_lease_hold WHERE workspace_id = @w AND lease_id = @l AND authorization_id = @a`,
			Params: params,
		}, spanner.QueryOptions{RequestTag: tag("reap")}).Do(func(row *spanner.Row) error {
			holdFound = true
			return row.Columns(&estimate, &ceiling, &deadline, &listed, &running, &seq, &snapSeq,
				&hasHash, &hasUsage, &hasBasis)
		})
		if err != nil {
			return err
		}
		if !holdFound {
			refused = RefusedNoHold
			return nil
		}
		if tick.Before(deadline.Add(s.cfg.Grace)) {
			refused = RefusedNotDue
			return nil
		}
		hasEvidence := snapSeq.Valid || running.Valid || hasHash || hasUsage || hasBasis
		if seq.Valid {
			if seq.Int64 < 1 || !snapSeq.Valid || !running.Valid || r.SnapshotOwnerSeq != seq.Int64 {
				return fmt.Errorf("store: a reap of %s has invalid snapshot state for record %d (hold %d)",
					r.AuthorizationID, r.SnapshotOwnerSeq, seq.Int64)
			}
		} else if !listed || hasEvidence || r.SnapshotOwnerSeq != 0 || r.Charge != 0 {
			return fmt.Errorf("store: a zero reap of %s requires a listed hold with no snapshot evidence",
				r.AuthorizationID)
		}
		want := int64(0)
		if running.Valid {
			want = min(running.Int64, reapBound(estimate, ceiling))
		}
		if r.Estimate != estimate || r.Ceiling != ceiling.Int64 || r.Charge != want {
			return fmt.Errorf("store: a reap of %s at %d of %d (ceiling %d) from record %d, and the hold is %d of %d "+
				"(ceiling %d) from record %d", r.AuthorizationID, r.Charge, r.Estimate, r.Ceiling, r.SnapshotOwnerSeq, want,
				estimate, ceiling.Int64, seq.Int64)
		}
		// What the reap charges above the hold is raised here, as an
		// append raises a front door's settle (Append): the lease draining,
		// as read above, so the raise lands on no closed lease.
		raise := max(r.Charge-r.Estimate, 0)
		if raise > 0 {
			params["raise"] = raise
			n, err := txn.UpdateWithOptions(ctx, spanner.Statement{
				SQL: `UPDATE tr_lease SET allocation = allocation + @raise, door_raised = door_raised + @raise
				       WHERE workspace_id = @w AND lease_id = @l AND state = 'draining'`,
				Params: params,
			}, spanner.QueryOptions{RequestTag: tag("reap")})
			if err != nil {
				return err
			}
			if n != 1 {
				return errors.New("store: the lease changed inside its own transaction")
			}
			if err := raiseFirstDonor(ctx, txn, ref, raise, "reap"); err != nil {
				return err
			}
		}
		// The row last: a statement that writes a commit timestamp bars
		// later statements on its table.
		params["r"], params["charge"], params["estimate"], params["seq"] = r.RecordID, r.Charge, r.Estimate, r.SnapshotOwnerSeq
		params["digest"], params["money"], params["raise"] = r.Digest, r.Money, raise
		_, err = txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL: `INSERT INTO tr_lease_drain (workspace_id, lease_id, authorization_id, record_id, kind, charge, estimate,
			                                 door_raise, record_digest, money, snapshot_owner_seq, cause, commit_ts)
			      VALUES (@w, @l, @a, @r, 'reap', @charge, @estimate, @raise, @digest, @money, @seq, 'reap',
			              PENDING_COMMIT_TIMESTAMP())`,
			Params: params,
		}, spanner.QueryOptions{RequestTag: tag("reap")})
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("reap")})
	if err != nil {
		return "", time.Time{}, err
	}
	if refused != "" {
		return refused, time.Time{}, nil
	}
	return "", resp.CommitTs.UTC(), nil
}
