package store

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// stagingTag marks the staging table's writes, counted apart from the
// lease's.
const stagingTag = "fastpath-staging"

// StagedRecord is a full request record staged until its pack's work is
// done (design §4.9), keyed by authorization and digest: an authorization
// can have two, an original and an enclave retry's compacted copy.
type StagedRecord struct {
	AuthorizationID string
	Digest          []byte
	Ref             LeaseRef
	Body            []byte
	MessageID       string
	PublishTime     time.Time
	// Origin is the record-topic message's origin attribute when set.
	// StageRecords adds each distinct one to tr_lease_staged.origins, in the
	// order they are staged; an empty one leaves those there as they are.
	Origin string
	// Origins are those StageRecords has added, which ReadStagedBatch gives.
	Origins []string
}

// ErrRetired means the lease has retired: it closed with every pack's work
// done, so nothing reads a record staged for it.
var ErrRetired = errors.New("store: the lease has retired")

// MaxStageRecords bounds the records StageRecords takes at once, and
// MaxStageBytes their bodies, well inside a commit's limits.
const (
	MaxStageRecords = 256
	MaxStageBytes   = 8 << 20
)

// StageRecord stages a full record, at least once, for a lease that has not
// retired: one transaction, tagged apart, reads the lease's retirement and
// writes the record, and writing it twice leaves one row. A pack's work
// waits for its winners' staged records, so a lease that has retired needs
// none: a record that comes after, a redelivery or a copy no winner names,
// is staged for no one (ErrRetired), and one whose lease's row is gone,
// neither (ErrNoLease). The retirement's write and this read exclude each
// other, so once a workspace's leases have retired and their staged records
// are dropped, no staged record of it returns.
func (s *Store) StageRecord(ctx context.Context, r StagedRecord) error {
	errs, err := s.StageRecords(ctx, []StagedRecord{r})
	if err != nil {
		return err
	}
	return errs[0]
}

// StageRecords stages records as StageRecord stages each, in one
// transaction: it reads the retirement of every lease they name and writes
// each whose lease has not retired. Each record's answer is its own, in
// errs, as StageRecord's would be (ErrRetired, ErrNoLease, or one it is
// refused for); err is the transaction's, and then none is staged. More than
// MaxStageRecords, or more than one record with bodies past MaxStageBytes,
// are refused: one record alone is staged whatever its size, as before.
func (s *Store) StageRecords(ctx context.Context, rs []StagedRecord) (errs []error, err error) {
	if len(rs) == 0 {
		return nil, nil
	}
	if len(rs) > MaxStageRecords {
		return nil, fmt.Errorf("store: %d records to stage at once, more than %d", len(rs), MaxStageRecords)
	}
	bytes := 0
	for _, r := range rs {
		bytes += len(r.Body)
	}
	if len(rs) > 1 && bytes > MaxStageBytes {
		return nil, fmt.Errorf("store: %d bytes of records to stage at once, more than %d", bytes, MaxStageBytes)
	}
	valid := make([]error, len(rs))
	seen := map[LeaseRef]bool{}
	var keys []spanner.KeySet
	for i, r := range rs {
		if r.AuthorizationID == "" || len(r.Digest) == 0 || len(r.Body) == 0 || r.MessageID == "" ||
			(r.Origin != "" && !record.ValidOrigin(r.Origin)) {
			valid[i] = errors.New("store: a staged record has an authorization, a digest, a body, a message ID and a valid origin if set")
			continue
		}
		if !seen[r.Ref] {
			seen[r.Ref] = true
			keys = append(keys, r.Ref.key())
		}
	}
	if len(keys) == 0 {
		return valid, nil
	}
	_, err = s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		// A retried attempt answers afresh.
		errs = append([]error(nil), valid...)
		retired := make(map[LeaseRef]bool, len(keys))
		err := txn.ReadWithOptions(ctx, "tr_lease", spanner.KeySets(keys...),
			[]string{"workspace_id", "lease_id", "retire_at"},
			&spanner.ReadOptions{RequestTag: stagingTag}).Do(func(row *spanner.Row) error {
			var ref LeaseRef
			var at spanner.NullTime
			if err := row.Columns(&ref.Workspace, &ref.LeaseID, &at); err != nil {
				return err
			}
			retired[ref] = at.Valid
			return nil
		})
		if err != nil {
			return err
		}
		type stageKey struct {
			auth   string
			digest string
		}
		var originKeys []spanner.KeySet
		seenOrigin := map[stageKey]bool{}
		for i, r := range rs {
			if errs[i] != nil {
				continue
			}
			gone, found := retired[r.Ref]
			switch {
			case !found:
				errs[i] = fmt.Errorf("%w: %v", ErrNoLease, r.Ref)
			case gone:
				errs[i] = fmt.Errorf("%w: %v", ErrRetired, r.Ref)
			case r.Origin != "":
				k := stageKey{r.AuthorizationID, string(r.Digest)}
				if !seenOrigin[k] {
					seenOrigin[k] = true
					originKeys = append(originKeys, spanner.Key{r.AuthorizationID, r.Digest})
				}
			}
		}
		var origins map[stageKey][]string
		if len(originKeys) > 0 {
			origins = make(map[stageKey][]string, len(originKeys))
			err := txn.ReadWithOptions(ctx, "tr_lease_staged", spanner.KeySets(originKeys...),
				[]string{"authorization_id", "record_digest", "origins"},
				&spanner.ReadOptions{RequestTag: stagingTag}).Do(func(row *spanner.Row) error {
				var auth string
				var digest []byte
				var existing []spanner.NullString
				if err := row.Columns(&auth, &digest, &existing); err != nil {
					return err
				}
				origins[stageKey{auth, string(digest)}] = given(existing)
				return nil
			})
			if err != nil {
				return err
			}
			for i, r := range rs {
				if errs[i] != nil || r.Origin == "" {
					continue
				}
				k := stageKey{r.AuthorizationID, string(r.Digest)}
				if !slices.Contains(origins[k], r.Origin) {
					origins[k] = append(origins[k], r.Origin)
				}
			}
		}
		var mutations []*spanner.Mutation
		for i, r := range rs {
			if errs[i] != nil {
				continue
			}
			k := stageKey{r.AuthorizationID, string(r.Digest)}
			if seenOrigin[k] {
				mutations = append(mutations, spanner.InsertOrUpdate("tr_lease_staged",
					[]string{"authorization_id", "record_digest", "workspace_id", "lease_id", "body", "message_id", "publish_time", "origins"},
					[]any{r.AuthorizationID, r.Digest, r.Ref.Workspace, r.Ref.LeaseID, r.Body, r.MessageID, r.PublishTime, origins[k]}))
				continue
			}
			mutations = append(mutations, spanner.InsertOrUpdate("tr_lease_staged",
				[]string{"authorization_id", "record_digest", "workspace_id", "lease_id", "body", "message_id", "publish_time"},
				[]any{r.AuthorizationID, r.Digest, r.Ref.Workspace, r.Ref.LeaseID, r.Body, r.MessageID, r.PublishTime}))
		}
		if len(mutations) == 0 {
			return nil
		}
		return txn.BufferWrite(mutations)
	}, spanner.TransactionOptions{TransactionTag: stagingTag})
	if err != nil {
		return nil, err
	}
	for i, r := range rs {
		if errors.Is(errs[i], ErrNoLease) {
			// The row FindLease found has gone (FindLease).
			s.found.forget(r.Ref.LeaseID)
		}
	}
	return errs, nil
}

// ReadStaged reads the staged record with an authorization and a digest,
// the winner's: the join is never by authorization alone (§4.9). It reports
// whether there is one.
func (s *Store) ReadStaged(ctx context.Context, authorization string, digest []byte) (StagedRecord, bool, error) {
	row, err := s.client.Single().ReadRowWithOptions(ctx, "tr_lease_staged", spanner.Key{authorization, digest},
		[]string{"workspace_id", "lease_id", "body", "message_id", "publish_time"},
		&spanner.ReadOptions{RequestTag: stagingTag})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return StagedRecord{}, false, nil
	}
	if err != nil {
		return StagedRecord{}, false, err
	}
	r := StagedRecord{AuthorizationID: authorization, Digest: digest}
	if err := row.Columns(&r.Ref.Workspace, &r.Ref.LeaseID, &r.Body, &r.MessageID, &r.PublishTime); err != nil {
		return StagedRecord{}, false, err
	}
	return r, true, nil
}

// StagedKey names a staged record: its authorization and digest.
type StagedKey struct {
	AuthorizationID string
	Digest          []byte
}

// MaxReadStaged bounds the staged records one ReadStagedBatch reads: a
// pack's winners at a thousand settles a second are some two hundred.
const MaxReadStaged = 500

// ReadStagedBatch reads the staged records with up to MaxReadStaged
// authorizations and digests, each a winner's, in one strong read, as
// ReadStaged reads one: the join is never by authorization alone (§4.9).
// It answers the records there are, each with its authorization and
// digest, in no order of its own; a key with no record has no answer, and
// a key given twice is answered once.
func (s *Store) ReadStagedBatch(ctx context.Context, keys ...StagedKey) ([]StagedRecord, error) {
	out, _, err := s.ReadStagedUpTo(ctx, math.MaxInt, keys...)
	return out, err
}

// errEnough ends a read that has as much as its caller takes.
var errEnough = errors.New("store: enough is read")

// ReadStagedUpTo is ReadStagedBatch, but for that it stops once the records it has
// are size bytes or more. It reports whether it did: then a key with no answer can
// have a record all the same.
func (s *Store) ReadStagedUpTo(ctx context.Context, size int, keys ...StagedKey) ([]StagedRecord, bool, error) {
	if len(keys) > MaxReadStaged {
		return nil, false, fmt.Errorf("store: %d staged records read at once, past %d", len(keys), MaxReadStaged)
	}
	if len(keys) == 0 {
		return nil, false, nil
	}
	set := make([]spanner.KeySet, 0, len(keys))
	for _, k := range keys {
		set = append(set, spanner.Key{k.AuthorizationID, k.Digest})
	}
	var out []StagedRecord
	err := s.client.Single().ReadWithOptions(ctx, "tr_lease_staged", spanner.KeySets(set...),
		[]string{"authorization_id", "record_digest", "workspace_id", "lease_id", "body", "message_id", "publish_time", "origins"},
		&spanner.ReadOptions{RequestTag: stagingTag}).Do(func(row *spanner.Row) error {
		var r StagedRecord
		var origins []spanner.NullString
		if err := row.Columns(&r.AuthorizationID, &r.Digest, &r.Ref.Workspace, &r.Ref.LeaseID, &r.Body, &r.MessageID,
			&r.PublishTime, &origins); err != nil {
			return err
		}
		r.Origins = given(origins)
		out = append(out, r)
		if size -= len(r.Body); size <= 0 {
			return errEnough
		}
		return nil
	})
	if errors.Is(err, errEnough) {
		// Every key can have been answered: a read of none of them is the end.
		return out, len(out) < len(set), nil
	}
	if err != nil {
		return nil, false, err
	}
	return out, false, nil
}

// given are the members of an array that are not null.
func given(all []spanner.NullString) (out []string) {
	for _, v := range all {
		if v.Valid {
			out = append(out, v.StringVal)
		}
	}
	return out
}

// MaxDropStaged bounds the staged records one DropStaged removes: each is
// two of a commit's mutations, its row's and its index entry's.
const MaxDropStaged = 1000

// DropStaged removes up to MaxDropStaged staged records that its caller
// knows nothing needs (§4.9): a pack's winners', once the pack's work is
// done, or those RetiredStaged reads.
func (s *Store) DropStaged(ctx context.Context, keys ...StagedKey) error {
	if len(keys) > MaxDropStaged {
		return fmt.Errorf("store: %d staged records dropped at once, past %d", len(keys), MaxDropStaged)
	}
	if len(keys) == 0 {
		return nil
	}
	mutations := make([]*spanner.Mutation, 0, len(keys))
	for _, k := range keys {
		mutations = append(mutations, spanner.Delete("tr_lease_staged", spanner.Key{k.AuthorizationID, k.Digest}))
	}
	_, err := s.client.Apply(ctx, mutations, spanner.TransactionTag(stagingTag))
	return err
}

// RetiredStaged reads up to limit staged records that nothing can need,
// since their lease has retired, closed with every pack's work done, or its
// row is gone, seven days after (§4.9): a record no winner names, such as a
// losing terminal's or an enclave retry's compacted copy, one a crash left
// between its pack's mark and its drop, and one a redelivery staged again
// after its drop, before the lease retired. A lease's row goes only once it
// has retired, and nothing is staged for a lease retired or gone
// (StageRecord), so neither kind needs it again. It reads the staged records' index on their lease, in one
// strong read.
func (s *Store) RetiredStaged(ctx context.Context, limit int) ([]StagedKey, error) {
	var out []StagedKey
	err := s.client.Single().QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT s.authorization_id, s.record_digest FROM tr_lease_staged@{FORCE_INDEX=tr_lease_staged_by_lease} AS s
		       LEFT JOIN tr_lease AS l ON l.workspace_id = s.workspace_id AND l.lease_id = s.lease_id
		       WHERE l.lease_id IS NULL OR l.retire_at IS NOT NULL
		       LIMIT @limit`,
		Params: map[string]any{"limit": int64(limit)},
	}, spanner.QueryOptions{RequestTag: stagingTag}).Do(func(row *spanner.Row) error {
		var k StagedKey
		if err := row.Columns(&k.AuthorizationID, &k.Digest); err != nil {
			return err
		}
		out = append(out, k)
		return nil
	})
	return out, err
}

// LeaseRecord is a record the pending work writes (§4.9): an
// authorization's generation and activity records, standing for production's,
// or a refund's or a release's disposition record. Cost is NULL when it is
// not known, never zero in its place.
type LeaseRecord struct {
	AuthorizationID string
	Kind            string
	Ref             LeaseRef
	Outcome         string
	Cost            spanner.NullInt64
	WinnerDigest    []byte
	BootBinding     []byte
	Body            []byte
}

// WriteRecords writes records, idempotent on authorization and kind: a
// record written twice, as after a crash between writing and marking the
// pack done, leaves one row.
func (s *Store) WriteRecords(ctx context.Context, records []LeaseRecord) error {
	mutations := make([]*spanner.Mutation, 0, len(records))
	for _, r := range records {
		if r.AuthorizationID == "" || len(r.Body) == 0 {
			return errors.New("store: a record has an authorization and a body")
		}
		mutations = append(mutations, spanner.InsertOrUpdate("tr_lease_record",
			[]string{"authorization_id", "kind", "workspace_id", "lease_id", "outcome", "cost", "winner_digest",
				"boot_binding", "body"},
			[]any{r.AuthorizationID, r.Kind, r.Ref.Workspace, r.Ref.LeaseID, r.Outcome, r.Cost, r.WinnerDigest,
				r.BootBinding, r.Body}))
	}
	_, err := s.client.Apply(ctx, mutations, spanner.TransactionTag(tag("write-records")))
	return err
}

// PendingPack names a pack whose work is not done.
type PendingPack struct {
	Ref           LeaseRef
	CommitVersion int64
}

// PendingPacks reads up to limit packs whose work is not done, in key order
// after the pack named by after (the zero PendingPack: from the first), in
// one strong read through the packs' index on that time: the sweep over
// closed leases' pending work. The sweep pages from the last pack it read
// and starts again from the first at the end, so a pack whose work cannot be
// done yet, such as one whose staged record is missing, holds up none after
// it.
func (s *Store) PendingPacks(ctx context.Context, after PendingPack, limit int) ([]PendingPack, error) {
	var out []PendingPack
	err := s.client.Single().QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT workspace_id, lease_id, commit_version FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work}
		       WHERE work_done_at IS NULL
		         AND (workspace_id > @w OR (workspace_id = @w AND (lease_id > @l OR (lease_id = @l AND commit_version > @v))))
		       ORDER BY workspace_id, lease_id, commit_version LIMIT @limit`,
		Params: map[string]any{"w": after.Ref.Workspace, "l": after.Ref.LeaseID, "v": after.CommitVersion, "limit": int64(limit)},
	}, spanner.QueryOptions{RequestTag: tag("pending-packs")}).Do(func(row *spanner.Row) error {
		var p PendingPack
		if err := row.Columns(&p.Ref.Workspace, &p.Ref.LeaseID, &p.CommitVersion); err != nil {
			return err
		}
		out = append(out, p)
		return nil
	})
	return out, err
}

// Disposition is the answer for an authorization (§4.5, §4.9), as today's
// helper answers one that is already terminal: settled, refunded,
// reaped_snapshot or released, with the cost where there is one; pending
// when no winner or record can be found.
type Disposition struct {
	Outcome string
	Cost    spanner.NullInt64
	// From says where the answer came from: the stored winner, the written
	// record, the lease the auditor closed without a winner for it, or
	// nowhere.
	From        string
	SnapshotSeq spanner.NullInt64
	Snapshot    *record.ReapSnapshot
	// Digest is the winning full record's SHA-256 for settled and
	// reaped_snapshot, read from the winner's pack work or from
	// tr_lease_record.winner_digest; nil when absent, malformed or for any
	// other outcome.
	Digest []byte
}

var outcomes = map[string]string{"settle": "settled", "refund": "refunded", "reap": "reaped_snapshot", "release": "released"}

func validWinnerKind(kind string) bool {
	_, ok := outcomes[kind]
	return ok
}

// Disposition answers for an authorization: from its stored winner while
// the winner is kept, then from its written records, then, for a lease the
// auditor closed with no winner for it, released, since the close released
// its hold uncharged. That answer rests on the packs going only with their
// lease's row: a kept row has every pack the lease stored, so none naming
// the authorization means no winner was stored, not one deleted whose
// record awaits rebuilding. A lease an operator closed answers pending,
// since the request may have run. An authorization the store cannot place
// answers pending, never released: a missing record is never read as a
// refund. The lease comes from the authorization's ID (tr_lease_by_id), and
// its packs from the lease, so the lookup is bounded.
func (s *Store) Disposition(ctx context.Context, authorization string) (Disposition, error) {
	pending := Disposition{Outcome: "pending", From: "nowhere"}
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	var lease *Lease
	if leaseID, err := LeaseOfAuthorization(authorization); err == nil {
		var l Lease
		found := false
		err := ro.QueryWithOptions(ctx, spanner.Statement{
			SQL:    `SELECT workspace_id, state, close_kind FROM tr_lease@{FORCE_INDEX=tr_lease_by_id} WHERE lease_id = @l`,
			Params: map[string]any{"l": leaseID},
		}, spanner.QueryOptions{RequestTag: tag("disposition")}).Do(func(row *spanner.Row) error {
			found = true
			l.Ref.LeaseID = leaseID
			return row.Columns(&l.Ref.Workspace, &l.State, &l.CloseKind)
		})
		if err != nil {
			return Disposition{}, err
		}
		if found {
			lease = &l
			packs, err := readPacks(ctx, ro, l.Ref, "disposition")
			if err != nil {
				return Disposition{}, err
			}
			for _, p := range packs {
				for _, w := range p.Winners {
					if w.AuthorizationID == authorization {
						d := Disposition{Outcome: outcomes[w.Kind], Cost: spanner.NullInt64{Int64: w.Charge, Valid: true},
							From: "winner"}
						if w.Kind == "reap" {
							seq, snap, err := parseWinnerReapSnapshot(ctx, ro, l.Ref, w)
							if err != nil {
								return Disposition{}, err
							}
							d.SnapshotSeq, d.Snapshot = seq, snap
						}
						if w.Kind == "settle" || w.Kind == "reap" {
							d.Digest = workDigest(w.Work)
						}
						return d, nil
					}
				}
			}
		}
	}
	d, found, err := recordDisposition(ctx, ro, authorization, lease)
	switch {
	case err != nil:
		return Disposition{}, err
	case found:
		return d, nil
	case lease != nil && lease.State == "closed" && lease.CloseKind.StringVal == "auditor":
		return Disposition{Outcome: "released", Cost: spanner.NullInt64{Int64: 0, Valid: true}, From: "closed"}, nil
	}
	return pending, nil
}

// WrittenDisposition is Disposition's answer from the authorization's written
// record alone, pending until there is one. It reads one authorization's
// rows by their key, where Disposition reads every winner its lease has: up
// to a pack a second for the lease's life. An append that finds an earlier row
// asks it (§4.5), since many can repeat at once while an owner is gone.
func (s *Store) WrittenDisposition(ctx context.Context, authorization string) (Disposition, error) {
	ro := s.client.Single()
	defer ro.Close()
	d, found, err := recordDisposition(ctx, ro, authorization, nil)
	if err == nil && !found {
		d = Disposition{Outcome: "pending", From: "nowhere"}
	}
	return d, err
}

// recordDisposition is the answer an authorization's written record gives,
// and whether it has one. lease is its lease's row, nil when not read.
func recordDisposition(ctx context.Context, ro *spanner.ReadOnlyTransaction, authorization string,
	lease *Lease) (Disposition, bool, error) {
	var d Disposition
	var rowKind, rowLeaseID string
	var winnerDigest, body []byte
	found := false
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT kind, lease_id, outcome, cost, winner_digest, IF(outcome = 'reaped_snapshot', body, NULL)
		        FROM tr_lease_record WHERE authorization_id = @a
		       ORDER BY CASE kind WHEN 'generation' THEN 0 WHEN 'disposition' THEN 1 ELSE 2 END LIMIT 1`,
		Params: map[string]any{"a": authorization},
	}, spanner.QueryOptions{RequestTag: tag("disposition")}).Do(func(row *spanner.Row) error {
		found = true
		return row.Columns(&rowKind, &rowLeaseID, &d.Outcome, &d.Cost, &winnerDigest, &body)
	})
	if err != nil || !found {
		return Disposition{}, false, err
	}
	if d.Outcome == "reaped_snapshot" {
		d.SnapshotSeq, d.Snapshot, err = parseRecordReapSnapshot(authorization, lease, rowKind, rowLeaseID, winnerDigest, body, d.Cost)
		if err != nil {
			return Disposition{}, false, err
		}
	}
	if (d.Outcome == "settled" || d.Outcome == "reaped_snapshot") && len(winnerDigest) == record.DigestSize {
		d.Digest = winnerDigest
	}
	d.From = "record"
	return d, true, nil
}

// workDigest is the full record's digest in a settle's or a reap's work. Work
// that cannot be read has none: it costs the answer its digest alone.
func workDigest(work []byte) []byte {
	f := readStrict(work, workKeys)
	digest := f.bytes("digest")
	f.require(f.num("v") == 1 && len(digest) == record.DigestSize, "unsupported version or digest")
	if f.err != nil {
		return nil
	}
	return digest
}

// SettleWork reads what the record comparer holds a settle to from its winner's
// work: the digest of the full record that won, what the lease held for the
// request, and the settle's origin, with when a front door published that
// record, all zero if the owner kept none. Work
// that is not one version 1 object with each member once, or whose origin and
// publish times no settle's record could have (record.SettleOrigin), is an
// error, and gives no origin. It gives its digest all the same where it has
// one, since the auditor did the work by that (auditor.Pending).
func SettleWork(work []byte) (digest []byte, estimate int64, origin record.SettleOrigin, err error) {
	f := readStrict(work, workKeys)
	f.noNulls(workKeys)
	f.require(f.num("v") == 1, "unsupported version")
	digest = f.bytes("digest")
	f.require(len(digest) == record.DigestSize, "digest is not %d bytes", record.DigestSize)
	estimate = f.num("est")
	var o record.SettleOrigin
	if f.has("origin") {
		o.Origin = f.text("origin")
		f.require(record.ValidOrigin(o.Origin), "origin %q", o.Origin)
	}
	if f.has("began") {
		o.PublishBegan = f.time("began")
	}
	if f.has("acked") {
		o.PublishAcked = f.time("acked")
	}
	if f.err == nil {
		f.err = o.Validate()
	}
	if f.err != nil {
		return onlyDigest(work), 0, record.SettleOrigin{}, f.err
	}
	return digest, estimate, o, nil
}

// onlyDigest is the digest that version 1 work states, whatever else is wrong
// with the work, or nil if it states none or more than one. A name is matched
// in any case, as encoding/json matches it for Pending.
func onlyDigest(work []byte) []byte {
	var stated struct {
		V      int    `json:"v"`
		Digest []byte `json:"digest"`
	}
	if json.Unmarshal(work, &stated) != nil || stated.V != 1 || len(stated.Digest) != record.DigestSize {
		return nil
	}
	versions, digests := 0, 0
	dec := json.NewDecoder(bytes.NewReader(work))
	if _, err := dec.Token(); err != nil {
		return nil
	}
	for dec.More() {
		name, err := dec.Token()
		var value json.RawMessage
		if err != nil || dec.Decode(&value) != nil {
			return nil
		}
		switch {
		case strings.EqualFold(name.(string), "v"):
			versions++
		case strings.EqualFold(name.(string), "digest"):
			digests++
		}
	}
	if versions != 1 || digests != 1 {
		return nil
	}
	return stated.Digest
}

var (
	workKeys = []string{"v", "est", "digest", "boot", "snap", "money", "cause",
		"counts", "endpoint", "gseq", "usage", "hash", "basis", "origin", "began", "acked"}
	reapRecordKeys = []string{"v", "lease", "a", "est", "ceil", "charge", "deadline", "at",
		"gseq", "hash", "usage", "snap", "basis", "boot", "counts", "endpoint"}
	// heartbeatKeys are what a reap at a heartbeat's snapshot may carry and a
	// zero reap, of a hold that never heartbeated, may not.
	heartbeatKeys = []string{"counts", "endpoint", "gseq", "usage", "hash", "basis"}
)

// parseWinnerReapSnapshot reads a reap winner's work: the owner sequence of the
// heartbeat it charged at, with that heartbeat's counts and endpoint when they
// were kept. A drain row's reap with no sequence is a zero reap only if its
// drain row says so too: 0 is the answer then. A winner stored without its work
// has none of this, which is not an error.
func parseWinnerReapSnapshot(ctx context.Context, ro *spanner.ReadOnlyTransaction, ref LeaseRef,
	w Winner) (spanner.NullInt64, *record.ReapSnapshot, error) {
	if len(w.Work) == 0 {
		return spanner.NullInt64{}, nil, nil
	}
	f := readStrict(w.Work, workKeys)
	f.noNulls(workKeys)
	f.require(f.num("v") == 1 && w.Charge >= 0, "unsupported version or charge")
	estimate, digest := f.num("est"), f.bytes("digest")
	f.require(len(digest) == record.DigestSize, "digest is not %d bytes", record.DigestSize)
	seq, snap := f.snapshot(w.Charge)
	var money []byte
	if w.FromDrain {
		f.require(w.RecordID == "reap-"+w.AuthorizationID && f.text("cause") == "reap" && !f.has("boot"),
			"not the reap of a drain row")
		money = f.bytes("money")
		m := readStrict(money, nil)
		m.require(m.num("charge") == w.Charge && m.num("est") == estimate && w.Charge <= m.bound(estimate) &&
			(len(m.raw) == 2 || len(m.raw) == 3 && m.has("ceil")), "it is not the winner's")
		f.require(m.err == nil, "money: %w", m.err)
		f.require(seq > 0 || w.Charge == 0 && !f.has(heartbeatKeys...), "a charge or a snapshot with no sequence")
	} else {
		// The owner's own record, which is numbered after the heartbeat's.
		n, _ := strconv.ParseInt(strings.TrimPrefix(w.RecordID, "o"), 10, 64)
		f.require(w.RecordID == fmt.Sprintf("o%d", n) && 0 < seq && seq < n && !f.has("money", "cause"),
			"not the reap of an owner's record")
	}
	if f.err != nil {
		return spanner.NullInt64{}, nil, fmt.Errorf("store: reap winner's work: %w", f.err)
	}
	if seq > 0 {
		return spanner.NullInt64{Int64: seq, Valid: true}, snap, nil
	}
	row, err := ro.ReadRowWithOptions(ctx, "tr_lease_drain",
		spanner.Key{ref.Workspace, ref.LeaseID, w.AuthorizationID, w.RecordID},
		[]string{"kind", "charge", "estimate", "door_raise", "record_digest", "money", "snapshot_owner_seq", "cause"},
		&spanner.ReadOptions{RequestTag: tag("disposition")})
	if err != nil {
		return spanner.NullInt64{}, nil, fmt.Errorf("store: a zero reap's drain row: %w", err)
	}
	var kind, cause string
	var charge, rowEstimate, doorRaise int64
	var rowDigest, rowMoney []byte
	var ownerSeq spanner.NullInt64
	if err := row.Columns(&kind, &charge, &rowEstimate, &doorRaise, &rowDigest, &rowMoney, &ownerSeq, &cause); err != nil {
		return spanner.NullInt64{}, nil, err
	}
	zero := spanner.NullInt64{Int64: 0, Valid: true}
	if kind != "reap" || cause != "reap" || charge != 0 || rowEstimate != estimate || doorRaise != 0 ||
		!bytes.Equal(rowDigest, digest) || !bytes.Equal(rowMoney, money) || ownerSeq != zero {
		return spanner.NullInt64{}, nil, errors.New("store: a zero reap's drain row is not a zero reap")
	}
	return zero, nil, nil
}

// parseRecordReapSnapshot reads the same from a reap's full record, once its
// winner is gone: the owner's (owner.dueReap), which is always at a heartbeat,
// or the auditor's (auditor.reapRecord), which with no sequence and no trace of
// a heartbeat is a zero reap.
func parseRecordReapSnapshot(auth string, lease *Lease, rowKind, rowLeaseID string, winnerDigest, body []byte,
	cost spanner.NullInt64) (spanner.NullInt64, *record.ReapSnapshot, error) {
	named, nameErr := LeaseOfAuthorization(auth)
	sum := sha256.Sum256(body)
	f := readStrict(body, reapRecordKeys)
	f.require(rowKind == "generation" || rowKind == "activity", "a record of kind %q", rowKind)
	f.require(bytes.Equal(sum[:], winnerDigest), "the body is not its winner's")
	f.require(record.ValidLease(rowLeaseID) && (lease == nil || lease.Ref.LeaseID == rowLeaseID) &&
		(nameErr != nil || named == rowLeaseID) && f.text("lease") == rowLeaseID && f.text("a") == auth,
		"another lease's or authorization's record")
	estimate, charge := f.num("est"), f.num("charge")
	f.require(cost.Valid && cost.Int64 == charge && charge <= f.bound(estimate), "charge is not its row's, or is past its bound")
	seq, snap := f.snapshot(charge)
	switch {
	case f.has("deadline") && !f.has("v", "at"):
		f.time("deadline")
		f.num("usage")
		f.require(f.num("gseq") > 0 && len(f.bytes("hash")) == record.DigestSize && len(f.bytes("basis")) > 0 &&
			len(f.bytes("boot")) > 0 && seq > 0, "an owner's reap without its heartbeat")
	case f.has("v") && f.has("at") && !f.has("deadline"):
		f.require(f.num("v") == 1, "unsupported version")
		f.time("at")
		for _, k := range []string{"boot", "usage", "hash", "basis"} {
			if f.has(k) {
				f.bytes(k)
			}
		}
		if f.has("gseq") {
			f.num("gseq")
		}
		f.require(seq > 0 || nameErr == nil && charge == 0 && !f.has(heartbeatKeys...), "neither a snapshot's reap nor a zero reap")
	default:
		f.require(false, "neither an owner's reap nor an auditor's")
	}
	if f.err != nil {
		return spanner.NullInt64{}, nil, fmt.Errorf("store: reap record: %w", f.err)
	}
	return spanner.NullInt64{Int64: seq, Valid: true}, snap, nil
}
