package store

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
)

// QuarantineMissing: the winner's full record was not staged long after its pack
// was committed. The repair pass (Pending.repair in internal/auditor) writes it
// once its record is, and takes the entry out.
const QuarantineMissing = "record_missing"

// UnstagedWinner is a winner, and the digest of the full record it won with.
type UnstagedWinner struct {
	Winner
	Digest []byte
}

// MaxRepair bounds the winners of one QuarantineUnstaged and the entries of one
// ReadQuarantine.
const MaxRepair = 500

// QuarantineUnstaged keeps in tr_lease_quarantine, for QuarantineMissing, those
// of some winners of one pack whose full record is still not staged, and returns
// the ids of those that are there now, for that or another reason. It keeps none
// of a pack whose work is done: its winners' staged records are dropped then.
//
// It reads the pack, the staged records and the entries by their keys, in the
// transaction that writes, so a record staged beside it is staged after it: the
// repair pass finds that one, or whoever writes it now finds the entry.
func (s *Store) QuarantineUnstaged(ctx context.Context, ref LeaseRef, version int64, winners []UnstagedWinner) ([]string, error) {
	if len(winners) > MaxRepair {
		return nil, LocalError{Err: fmt.Errorf("store: %d winners to quarantine at once, past %d", len(winners), MaxRepair)}
	}
	if len(winners) == 0 {
		return nil, nil
	}
	var ids []string
	_, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		var err error
		// Each run of it says what it found alone.
		ids, err = quarantineUnstaged(ctx, txn, ref, version, winners)
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("quarantine-unstaged")})
	if err != nil {
		return nil, err
	}
	return ids, nil
}

func quarantineUnstaged(
	ctx context.Context, txn *spanner.ReadWriteTransaction, ref LeaseRef, version int64, winners []UnstagedWinner,
) (kept []string, err error) {
	options := &spanner.ReadOptions{RequestTag: tag("quarantine-unstaged")}
	row, err := txn.ReadRowWithOptions(ctx, "tr_lease_winners", spanner.Key{ref.Workspace, ref.LeaseID, version},
		[]string{"work_done_at"}, options)
	if err != nil {
		return nil, err
	}
	var done spanner.NullTime
	if err := row.Column(0, &done); err != nil || done.Valid {
		return nil, err
	}
	ids, keys := make([]string, len(winners)), make([]spanner.KeySet, len(winners))
	for i, w := range winners {
		ids[i], keys[i] = w.AuthorizationID, spanner.Key{w.AuthorizationID, w.Digest}
	}
	staged := map[string]bool{}
	if err := txn.ReadWithOptions(ctx, "tr_lease_staged", spanner.KeySets(keys...), []string{"authorization_id"}, options).
		Do(func(row *spanner.Row) error {
			var id string
			err := row.Column(0, &id)
			staged[id] = true
			return err
		}); err != nil {
		return nil, err
	}
	entries, err := readQuarantined(ctx, txn, ids)
	if err != nil {
		return nil, err
	}
	var mutations []*spanner.Mutation
	for _, w := range winners {
		if staged[w.AuthorizationID] {
			continue
		}
		kept = append(kept, w.AuthorizationID)
		if _, has := entries[w.AuthorizationID]; has {
			continue
		}
		m, err := quarantineEntry(ref, w.Winner, QuarantineMissing, nil)
		if err != nil {
			return nil, err
		}
		mutations = append(mutations, m)
	}
	return kept, txn.BufferWrite(mutations)
}

// quarantineEntry inserts a row of tr_lease_quarantine.
func quarantineEntry(ref LeaseRef, w Winner, reason string, record []byte) (*spanner.Mutation, error) {
	entry, err := json.Marshal(w)
	if err != nil {
		return nil, err
	}
	return spanner.InsertMap("tr_lease_quarantine", map[string]any{"authorization_id": w.AuthorizationID, "reason": reason,
		"record": record, "workspace_id": ref.Workspace, "lease_id": ref.LeaseID, "winner": entry,
		"quarantined_at": spanner.CommitTimestamp}), nil
}

// QuarantineEntry is a row of tr_lease_quarantine, but for its record. Winner is
// zero if what the row has cannot be read.
type QuarantineEntry struct {
	ID     string
	Ref    LeaseRef
	Reason string
	Winner Winner
	At     time.Time
}

// ReadQuarantine reads up to limit entries of tr_lease_quarantine, in the order
// of their ids, after the one that after names. It reads by the primary key.
func (s *Store) ReadQuarantine(ctx context.Context, after string, limit int) ([]QuarantineEntry, error) {
	limit = min(limit, MaxRepair)
	var out []QuarantineEntry
	err := s.client.Single().ReadWithOptions(ctx, "tr_lease_quarantine",
		spanner.KeyRange{Start: spanner.Key{after}, End: spanner.Key{}, Kind: spanner.OpenClosed},
		[]string{"authorization_id", "workspace_id", "lease_id", "reason", "winner", "quarantined_at"},
		&spanner.ReadOptions{RequestTag: tag("read-quarantine"), Limit: limit}).Do(func(row *spanner.Row) error {
		var e QuarantineEntry
		var winner []byte
		if err := row.Columns(&e.ID, &e.Ref.Workspace, &e.Ref.LeaseID, &e.Reason, &winner, &e.At); err != nil {
			return err
		}
		if json.Unmarshal(winner, &e.Winner) != nil || e.Winner.AuthorizationID != e.ID {
			e.Winner = Winner{}
		}
		out = append(out, e)
		return nil
	})
	return out, err
}

// ClearMissing takes out of tr_lease_quarantine those of some entries, at most
// MaxRepair, that are there for want of their record. It deletes by the primary key.
func (s *Store) ClearMissing(ctx context.Context, ids []string) error {
	if len(ids) == 0 {
		return nil
	}
	_, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL:    `DELETE FROM tr_lease_quarantine WHERE authorization_id IN UNNEST(@ids) AND reason = @reason`,
			Params: map[string]any{"ids": ids, "reason": QuarantineMissing},
		}, spanner.QueryOptions{RequestTag: tag("clear-missing")})
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("clear-missing")})
	return err
}

// Retired tells which of some leases have retired, or are gone, as only those
// that retired are: no open authorization row names one (section 4.1). It reads
// by the primary key.
func (s *Store) Retired(ctx context.Context, refs []LeaseRef) (map[LeaseRef]bool, error) {
	keys := make([]spanner.KeySet, 0, len(refs))
	out := make(map[LeaseRef]bool, len(refs))
	for _, ref := range refs {
		if !out[ref] {
			out[ref] = true
			keys = append(keys, ref.key())
		}
	}
	if len(keys) == 0 {
		return out, nil
	}
	err := s.client.Single().ReadWithOptions(ctx, "tr_lease", spanner.KeySets(keys...),
		[]string{"workspace_id", "lease_id", "retire_at"}, &spanner.ReadOptions{RequestTag: tag("read-quarantine")}).
		Do(func(row *spanner.Row) error {
			var ref LeaseRef
			var at spanner.NullTime
			err := row.Columns(&ref.Workspace, &ref.LeaseID, &at)
			out[ref] = at.Valid
			return err
		})
	return out, err
}
