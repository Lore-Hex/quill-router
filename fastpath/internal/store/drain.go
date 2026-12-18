package store

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// DrainTerminal is a terminal a front door appends to a lease's drain log
// (§4.5): a settle or a refund the owner does not take. RecordID is minted
// by the front door and reused on that append's retries. Money is the
// record's money fields, and Digest its full record's digest; Cause names
// the event that caused the append, for the spike's traces.
type DrainTerminal struct {
	Ref             LeaseRef
	AuthorizationID string
	RecordID        string
	Kind            string
	Charge          int64
	Estimate        int64
	Digest          []byte
	Money           []byte
	Cause           string
	// Origin, PublishBegan and PublishAcked are a settle's origin and its
	// full record's publish interval (§4.3). Only a settle carries them.
	// They are not part of terminal identity on retry, and Append writes
	// them with no switch because the columns exist in tr_lease_drain
	// before this release runs.
	Origin       string
	PublishBegan time.Time
	PublishAcked time.Time
}

// AppendResult is an append's outcome: the raise it made on the lease, and
// its commit; or for a retry whose row is there, that row's raise and
// commit. Refused is a closed lease, which writes nothing; the
// authorization's answer then comes from its disposition.
type AppendResult struct {
	Raise    int64
	CommitTS time.Time
	Refused  Refusal
	// HadRow reports whether the authorization had a row in this lease's
	// drain log before this append.
	HadRow bool
}

// Append appends a terminal to a lease's drain log in its own transaction,
// conditional on the lease not being closed (§4.5). For an authorization's
// first row in the lease, a charge above the hold's estimate raises the
// lease's allocation, its first donor's and that shard's reservation by the
// difference, in the same transaction as the row and under the same condition
// (§4.2), so no raise exists without its row and none lands on a closed
// lease. A later row raises nothing (door_raise is 0): the first row in the
// log's order wins over any later one, and the transaction reads the range
// that would hold an earlier one, so two appends at once are ordered by their
// commits. The row is written last, with its commit timestamp, and read in
// the order of that timestamp, then record ID. An append retried with its
// record ID finds its row and writes nothing; retried once the lease is
// closed, it is refused like a first append, so the authorization's
// disposition answers it (its row was decided with the lease's order).
func (s *Store) Append(ctx context.Context, t DrainTerminal) (AppendResult, error) {
	if t.AuthorizationID == "" || t.RecordID == "" || t.Cause == "" || (t.Kind != "settle" && t.Kind != "refund") ||
		t.Charge < 0 || t.Estimate < 0 || len(t.Money) == 0 {
		return AppendResult{}, errors.New("store: an append needs an authorization, a record ID, a settle or refund, " +
			"charges that are not negative, money fields and a cause")
	}
	origin := record.SettleOrigin{Origin: t.Origin, PublishBegan: t.PublishBegan, PublishAcked: t.PublishAcked}
	if t.Kind != "settle" && !origin.Zero() {
		return AppendResult{}, errors.New("store: only a settle carries an origin or publish interval")
	}
	if t.Kind == "settle" {
		if err := origin.Validate(); err != nil {
			return AppendResult{}, fmt.Errorf("store: %w", err)
		}
	}
	var out AppendResult
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = AppendResult{}
		found := false
		err := txn.ReadWithOptions(ctx, "tr_lease_drain",
			spanner.Key{t.Ref.Workspace, t.Ref.LeaseID, t.AuthorizationID}.AsPrefix(),
			[]string{"record_id", "kind", "charge", "estimate", "record_digest", "door_raise", "commit_ts"},
			&spanner.ReadOptions{RequestTag: tag("append")}).Do(func(row *spanner.Row) error {
			var id, kind string
			var charge, estimate, raise int64
			var digest []byte
			var commitTS time.Time
			if err := row.Columns(&id, &kind, &charge, &estimate, &digest, &raise, &commitTS); err != nil {
				return err
			}
			out.HadRow = true
			if id != t.RecordID {
				return nil
			}
			if kind != t.Kind || charge != t.Charge || estimate != t.Estimate || !bytes.Equal(digest, t.Digest) {
				return fmt.Errorf("store: record %s is another terminal's", t.RecordID)
			}
			found, out.Raise, out.CommitTS = true, raise, commitTS
			return nil
		})
		if err != nil {
			return err
		}
		closed, err := leaseClosed(ctx, txn, t.Ref)
		if err != nil || closed {
			if closed {
				out.Refused = RefusedClosed
			}
			return err
		}
		if found {
			return nil
		}
		if !out.HadRow && t.Charge > t.Estimate {
			out.Raise = t.Charge - t.Estimate
			params := t.Ref.params()
			params["raise"] = out.Raise
			n, err := txn.UpdateWithOptions(ctx, spanner.Statement{
				SQL: `UPDATE tr_lease SET allocation = allocation + @raise, door_raised = door_raised + @raise
				       WHERE workspace_id = @w AND lease_id = @l AND state != 'closed'`,
				Params: params,
			}, spanner.QueryOptions{RequestTag: tag("append")})
			if err != nil {
				return err
			}
			if n != 1 {
				return errors.New("store: the lease changed inside its own transaction")
			}
			if err := raiseFirstDonor(ctx, txn, t.Ref, out.Raise, "append"); err != nil {
				return err
			}
		}
		// The row last: a statement that writes a commit timestamp bars
		// later statements on its table.
		params := t.Ref.params()
		params["a"], params["r"], params["kind"], params["charge"], params["estimate"] = t.AuthorizationID, t.RecordID, t.Kind, t.Charge, t.Estimate
		params["raise"], params["digest"], params["money"], params["cause"] = out.Raise, t.Digest, t.Money, t.Cause
		params["origin"] = spanner.NullString{StringVal: t.Origin, Valid: t.Origin != ""}
		params["publish_began"] = spanner.NullTime{Time: t.PublishBegan, Valid: !t.PublishBegan.IsZero()}
		params["publish_acked"] = spanner.NullTime{Time: t.PublishAcked, Valid: !t.PublishAcked.IsZero()}
		// Written with no switch: origin, publish_began and publish_acked
		// exist in tr_lease_drain before this release runs.
		_, err = txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL: `INSERT INTO tr_lease_drain (workspace_id, lease_id, authorization_id, record_id, kind, charge, estimate,
			                                 door_raise, record_digest, money, cause, commit_ts, origin, publish_began, publish_acked)
			      VALUES (@w, @l, @a, @r, @kind, @charge, @estimate, @raise, @digest, @money, @cause, PENDING_COMMIT_TIMESTAMP(),
			              @origin, @publish_began, @publish_acked)`,
			Params: params,
		}, spanner.QueryOptions{RequestTag: tag("append")})
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("append")})
	if err != nil {
		return AppendResult{}, err
	}
	if out.Refused == "" && out.CommitTS.IsZero() {
		out.CommitTS = resp.CommitTs.UTC()
	}
	return out, nil
}

// leaseClosed reads whether a lease is closed, or gone, in the append's
// transaction.
func leaseClosed(ctx context.Context, txn *spanner.ReadWriteTransaction, ref LeaseRef) (bool, error) {
	row, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(), []string{"state"},
		&spanner.ReadOptions{RequestTag: tag("append")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	var state string
	if err := row.Column(0, &state); err != nil {
		return false, err
	}
	return state == "closed", nil
}

// DrainRow is a row of a lease's drain log.
type DrainRow struct {
	AuthorizationID  string
	RecordID         string
	Kind             string
	Charge           int64
	Estimate         int64
	DoorRaise        int64
	Digest           []byte
	Money            []byte
	SnapshotOwnerSeq spanner.NullInt64
	Cause            string
	CommitTS         time.Time
	Origin           spanner.NullString
	PublishBegan     spanner.NullTime
	PublishAcked     spanner.NullTime
}

// SettleOrigin is what the row states of where its settle came from, or
// nothing if no writer could have stated it: it is there to compare wires, and
// must not keep a lease's rows from being read.
func (d DrainRow) SettleOrigin() record.SettleOrigin {
	o := record.SettleOrigin{Origin: d.Origin.StringVal}
	if d.PublishBegan.Valid || d.PublishAcked.Valid {
		o.PublishBegan, o.PublishAcked = d.PublishBegan.Time.UTC(), d.PublishAcked.Time.UTC()
		if o.PublishBegan.IsZero() || o.PublishAcked.IsZero() {
			return record.SettleOrigin{}
		}
	}
	if o.Validate() != nil {
		return record.SettleOrigin{}
	}
	return o
}

const drainColumns = `authorization_id, record_id, kind, charge, estimate, door_raise, record_digest, money,
	snapshot_owner_seq, cause, commit_ts, origin, publish_began, publish_acked`

func scanDrainRows(iter *spanner.RowIterator) ([]DrainRow, error) {
	var rows []DrainRow
	err := iter.Do(func(row *spanner.Row) error {
		var d DrainRow
		if err := row.Columns(&d.AuthorizationID, &d.RecordID, &d.Kind, &d.Charge, &d.Estimate, &d.DoorRaise,
			&d.Digest, &d.Money, &d.SnapshotOwnerSeq, &d.Cause, &d.CommitTS,
			&d.Origin, &d.PublishBegan, &d.PublishAcked); err != nil {
			return err
		}
		rows = append(rows, d)
		return nil
	})
	return rows, err
}

// ReadDrainSince reads a lease's drain log past a cursor, in the log's
// order, commit timestamp then record ID (§4.5), in one strong read. The
// cursor is the timestamp of the read before: every row committed at or
// before it was visible to that read, and a later commit has a later
// timestamp, so rows that share a timestamp come together and none is
// skipped, and an empty read still moves the cursor on. It returns the rows
// and this read's timestamp, the next cursor; the zero time reads the log
// from its start. Owners adopt from it, and the auditor reads a draining
// lease's terminals from it.
func (s *Store) ReadDrainSince(ctx context.Context, ref LeaseRef, cursor time.Time) ([]DrainRow, time.Time, error) {
	params := ref.params()
	params["cursor"] = cursor
	return s.readDrain(ctx, "read-drain-since", spanner.Statement{
		SQL: `SELECT ` + drainColumns + ` FROM tr_lease_drain@{FORCE_INDEX=tr_lease_drain_by_commit}
		       WHERE workspace_id = @w AND lease_id = @l AND commit_ts > @cursor ORDER BY commit_ts, record_id`,
		Params: params,
	})
}

// ReadHoldDrainRows reads one authorization's rows in a lease's drain log,
// in the log's order, in one strong read: the first is the one a terminal
// for it there wins with. The reaper reads it before it reaps the hold, as
// the backstop (§4.5).
func (s *Store) ReadHoldDrainRows(ctx context.Context, ref LeaseRef, authorization string) ([]DrainRow, time.Time, error) {
	params := ref.params()
	params["a"] = authorization
	return s.readDrain(ctx, "read-hold-drain-rows", spanner.Statement{
		SQL: `SELECT ` + drainColumns + ` FROM tr_lease_drain
		       WHERE workspace_id = @w AND lease_id = @l AND authorization_id = @a ORDER BY commit_ts, record_id`,
		Params: params,
	})
}

func (s *Store) readDrain(ctx context.Context, operation string, statement spanner.Statement) ([]DrainRow, time.Time, error) {
	ro := s.client.Single()
	defer ro.Close()
	rows, err := scanDrainRows(ro.QueryWithOptions(ctx, statement, spanner.QueryOptions{RequestTag: tag(operation)}))
	if err != nil {
		return nil, time.Time{}, err
	}
	read, err := readTimestamp(ro)
	return rows, read, err
}
