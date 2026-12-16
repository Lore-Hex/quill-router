package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
)

// Pack is one commit's winners.
type Pack struct {
	CommitVersion int64
	Winners       []Winner
	WorkDoneAt    spanner.NullTime
}

// Loaded is what a member loads to take over a lease (§4.8): its row, with
// its version and progress, its stored open holds and, once the lease is not
// open, its winners, all from one snapshot, whose timestamp comes too. While
// a lease is open only its owner publishes terminals, so its winners are
// needed only once it drains (LoadWinners).
type Loaded struct {
	Lease  Lease
	Holds  []HoldRow
	Packs  []Pack
	Chunks []Chunk
	ReadTS time.Time
}

// Load reads a lease for a member, in one read-only transaction.
func (s *Store) Load(ctx context.Context, ref LeaseRef) (Loaded, error) {
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	row, err := ro.ReadRowWithOptions(ctx, "tr_lease", ref.key(), leaseColumns, &spanner.ReadOptions{RequestTag: tag("load")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		// The row FindLease found, if it found this one, has gone
		// (FindLease).
		s.found.forget(ref.LeaseID)
		return Loaded{}, fmt.Errorf("%w: %v", ErrNoLease, ref)
	}
	if err != nil {
		return Loaded{}, err
	}
	out := Loaded{Lease: Lease{Ref: ref}}
	if err := out.Lease.scan(row); err != nil {
		return Loaded{}, err
	}
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT authorization_id, estimate, deadline, listed, snapshot_seq, snapshot_hash, snapshot_usage,
		             running_charge, snapshot_owner_seq, reap_basis, boot_binding, ceiling
		        FROM tr_lease_hold WHERE workspace_id = @w AND lease_id = @l ORDER BY authorization_id`,
		Params: ref.params(),
	}, spanner.QueryOptions{RequestTag: tag("load")}).Do(func(row *spanner.Row) error {
		var h HoldRow
		if err := row.Columns(&h.AuthorizationID, &h.Estimate, &h.Deadline, &h.Listed, &h.SnapshotSeq, &h.SnapshotHash,
			&h.SnapshotUsage, &h.RunningCharge, &h.SnapshotOwnerSeq, &h.ReapBasis, &h.Boot, &h.Ceiling); err != nil {
			return err
		}
		out.Holds = append(out.Holds, h)
		return nil
	})
	if err != nil {
		return Loaded{}, err
	}
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT chunk_seq, holds FROM tr_lease_handoff
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY chunk_seq`,
		Params: ref.params(),
	}, spanner.QueryOptions{RequestTag: tag("load")}).Do(func(row *spanner.Row) error {
		var c Chunk
		if err := row.Columns(&c.Seq, &c.Holds); err != nil {
			return err
		}
		out.Chunks = append(out.Chunks, c)
		return nil
	})
	if err != nil {
		return Loaded{}, err
	}
	if out.Lease.State != "open" {
		if out.Packs, err = readPacks(ctx, ro, ref, "load"); err != nil {
			return Loaded{}, err
		}
	}
	out.ReadTS, err = readTimestamp(ro)
	return out, err
}

// LoadWinners reads a lease's winners, every commit's pack in version order,
// in one strong read: for a member that loaded the lease open and has seen
// it drain since.
func (s *Store) LoadWinners(ctx context.Context, ref LeaseRef) ([]Pack, time.Time, error) {
	ro := s.client.Single()
	defer ro.Close()
	packs, err := readPacks(ctx, ro, ref, "load-winners")
	if err != nil {
		return nil, time.Time{}, err
	}
	read, err := readTimestamp(ro)
	return packs, read, err
}

// querier is a transaction that reads, read-only or read-write.
type querier interface {
	QueryWithOptions(ctx context.Context, statement spanner.Statement, opts spanner.QueryOptions) *spanner.RowIterator
}

func readPacks(ctx context.Context, q querier, ref LeaseRef, operation string) ([]Pack, error) {
	var packs []Pack
	err := q.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT commit_version, pack, winner_count, work_done_at FROM tr_lease_winners
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY commit_version`,
		Params: ref.params(),
	}, spanner.QueryOptions{RequestTag: tag(operation)}).Do(func(row *spanner.Row) error {
		var p Pack
		var body []byte
		var winnerCount int64
		if err := row.Columns(&p.CommitVersion, &body, &winnerCount, &p.WorkDoneAt); err != nil {
			return err
		}
		winners, err := decodePackStrict(body, winnerCount)
		if err != nil {
			return fmt.Errorf("store: pack %d of %v: %w", p.CommitVersion, ref, err)
		}
		won := make(map[string]bool, len(winners))
		for _, w := range winners {
			if won[w.AuthorizationID] {
				return fmt.Errorf("store: pack %d of %v decides an authorization twice", p.CommitVersion, ref)
			}
			won[w.AuthorizationID] = true
		}
		p.Winners = winners
		packs = append(packs, p)
		return nil
	})
	return packs, err
}

var (
	packKeys   = []string{"v", "winners"}
	winnerKeys = []string{"a", "kind", "charge", "from_drain", "record_id", "work"}
)

// decodePackStrict decodes a tr_lease_winners.pack body, which must hold
// winnerCount winners. A winner's work is kept raw and unread, so a malformed
// optional snapshot in one cannot block the rest of the lease.
func decodePackStrict(body []byte, winnerCount int64) ([]Winner, error) {
	f := readStrict(body, packKeys, "winners")
	f.require(f.num("v") == 1, "unsupported pack version")
	var elems []json.RawMessage
	list := f.raw["winners"]
	f.require(len(list) > 0 && list[0] == '[' && json.Unmarshal(list, &elems) == nil, "winners is not an array")
	f.require(int64(len(elems)) == winnerCount, "%d winners, and winner_count is %d", len(elems), winnerCount)
	if f.err != nil {
		return nil, f.err
	}
	winners := make([]Winner, len(elems))
	for i, elem := range elems {
		f := readStrict(elem, winnerKeys, "work")
		w := Winner{AuthorizationID: f.text("a"), Kind: f.text("kind"), Charge: f.num("charge"),
			RecordID: f.text("record_id"), Work: f.raw["work"]}
		f.require(w.AuthorizationID != "" && w.RecordID != "", "no authorization or no record")
		f.require(validWinnerKind(w.Kind), "unsupported kind %q", w.Kind)
		if f.has("from_drain") {
			v := string(f.raw["from_drain"])
			f.require(v == "true" || v == "false", "from_drain is not a boolean")
			w.FromDrain = v == "true"
		}
		if f.err != nil {
			return nil, fmt.Errorf("winner %d: %w", i, f.err)
		}
		winners[i] = w
	}
	return winners, nil
}
