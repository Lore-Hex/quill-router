package store

import (
	"context"
	"errors"
	"slices"
	"time"

	"cloud.google.com/go/spanner"
)

const (
	// CensusMinDelay is the minimum elapsed time after T before LeaseCensus may
	// run (docs/design/fast-admission-terminals.md, section 4.1).
	CensusMinDelay = time.Hour
	// CensusCutoffSkew is added to T to form the census cutoff.
	CensusCutoffSkew = time.Minute
	// DefaultCensusPageSize bounds each per-state read in ListUnretiredLeases
	// when pageSize is 0.
	DefaultCensusPageSize = 1000
	censusOp              = "lease-census"
)

// leaseStates lists every state allowed by tr_lease_state in fastpath.sql.
var leaseStates = []string{"open", "draining", "closed"}

const (
	censusListFirstSQL = `SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=` + leaseByRetirementIndex + `}
	 WHERE state = @state AND retire_at IS NULL
	 ORDER BY workspace_id, lease_id LIMIT @limit`
	censusListAfterSQL = `SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=` + leaseByRetirementIndex + `}
	 WHERE state = @state AND retire_at IS NULL
	   AND (workspace_id > @w OR (workspace_id = @w AND lease_id > @l))
	 ORDER BY workspace_id, lease_id LIMIT @limit`
	censusRaiseFloorSQL = `UPDATE tr_lease SET admit_floor = @cutoff
	 WHERE workspace_id = @w AND lease_id = @l AND retire_at IS NULL
	   AND (admit_floor IS NULL OR admit_floor < @cutoff)`
)

// errCensusFound stops censusSeek's iterator at the first open row whose
// created_at is strictly before the cutoff.
var errCensusFound = errors.New("store: open authorization row before census cutoff")

var errCensusLeaseChanged = errors.New("lease_changed")

// LeaseCensusOptions configures LeaseCensus
// (docs/design/fast-admission-terminals.md, section 4.1, census steps 1 to 3).
type LeaseCensusOptions struct {
	// T is the anchor time; the cutoff is T plus CensusCutoffSkew.
	T time.Time
	// Now is the caller's clock reading; LeaseCensus refuses when Now is before
	// T plus CensusMinDelay.
	Now time.Time
	// Apply raises admit_floor to the cutoff for each unretired lease in a
	// read-write transaction when true. When false, it reads only and raises no
	// floor.
	Apply bool
	// PageSize bounds each per-state query inside the listing read-only
	// transaction; 0 uses DefaultCensusPageSize.
	PageSize int
	// TxnTimeout bounds each per-lease transaction inside the caller's context
	// deadline; 0 uses DefaultTxnTimeout.
	TxnTimeout time.Duration
}

// LeaseCensusResult summarizes a LeaseCensus run. FoundLeaseIDs contains lease
// ids only, sorted and never nil.
type LeaseCensusResult struct {
	T                      time.Time
	Cutoff                 time.Time
	Earliest               time.Time
	ReadAt                 time.Time
	Applied                bool
	Refused                bool
	RefusedReason          string
	LeasesListed           int
	LeasesChecked          int
	LeasesSkippedRetired   int
	FloorsRaised           int
	WouldRaiseFloors       int
	FloorsAlreadyAtOrAbove int
	FoundLeaseIDs          []string
}

// ListUnretiredLeases lists every lease whose retire_at IS NULL through
// tr_lease_by_retirement, one state at a time, all inside a single read-only
// transaction so a lease changing state between reads cannot be missed. It
// returns the listed leases and the read-only transaction's timestamp in UTC.
func (s *Store) ListUnretiredLeases(ctx context.Context, pageSize int) ([]LeaseRef, time.Time, error) {
	if pageSize < 0 {
		return nil, time.Time{}, errors.New("store: page size must be positive")
	}
	if pageSize == 0 {
		pageSize = DefaultCensusPageSize
	}
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	out := []LeaseRef{}
	for _, state := range leaseStates {
		var after LeaseRef
		started := false
		for {
			stmt := spanner.Statement{
				SQL:    censusListFirstSQL,
				Params: map[string]any{"state": state, "limit": int64(pageSize)},
			}
			if started {
				stmt.SQL = censusListAfterSQL
				stmt.Params["w"] = after.Workspace
				stmt.Params["l"] = after.LeaseID
			}
			count := 0
			var last LeaseRef
			err := ro.QueryWithOptions(ctx, stmt, lowPriority(censusOp)).Do(func(row *spanner.Row) error {
				var r LeaseRef
				if err := row.Columns(&r.Workspace, &r.LeaseID); err != nil {
					return err
				}
				out = append(out, r)
				last = r
				count++
				return nil
			})
			if err != nil {
				return nil, time.Time{}, sanitizeOpErr(censusOp, "", "", err)
			}
			if count < pageSize {
				break
			}
			after = last
			started = true
		}
	}
	readTS, err := readTimestamp(ro)
	if err != nil {
		return nil, time.Time{}, sanitizeOpErr(censusOp, "", "", err)
	}
	return out, readTS, nil
}

// LeaseCensus checks whether any open leased authorization row was created
// before T plus one minute (section 4.1). It refuses earlier than an hour after
// T (checked against both opts.Now and the listing transaction's Spanner read
// timestamp). Otherwise it lists all unretired leases in one read-only
// transaction, then inspects each lease in turn: retired or deleted leases are
// skipped; when opts.Apply is true, each remaining lease's read-write
// transaction raises admit_floor to the cutoff (never lowering it) and seeks
// tr_gateway_authorization_by_lease for an open row with created_at < cutoff.
// When opts.Apply is false, it reads only and writes nothing. Each per-lease
// transaction runs at LOW priority (including commits) under opts.TxnTimeout
// (default DefaultTxnTimeout) inside ctx's deadline, and operational errors are
// sanitized to carry only a short code and, for per-lease failures, lease_id.
func (s *Store) LeaseCensus(ctx context.Context, opts LeaseCensusOptions) (LeaseCensusResult, error) {
	if opts.T.IsZero() {
		return LeaseCensusResult{}, errors.New("store: T timestamp is required")
	}
	if opts.Now.IsZero() {
		return LeaseCensusResult{}, errors.New("store: now timestamp is required")
	}
	if opts.PageSize < 0 {
		return LeaseCensusResult{}, errors.New("store: page size must be positive")
	}
	if opts.TxnTimeout < 0 {
		return LeaseCensusResult{}, errors.New("store: transaction timeout must not be negative")
	}
	txnTimeout := opts.TxnTimeout
	if txnTimeout == 0 {
		txnTimeout = DefaultTxnTimeout
	}
	t := opts.T.UTC()
	now := opts.Now.UTC()
	cutoff := t.Add(CensusCutoffSkew)
	earliest := t.Add(CensusMinDelay)
	out := LeaseCensusResult{
		T:             t,
		Cutoff:        cutoff,
		Earliest:      earliest,
		Applied:       opts.Apply,
		FoundLeaseIDs: []string{},
	}
	if now.Before(earliest) {
		out.Refused = true
		out.RefusedReason = "earlier than one hour after T"
		return out, nil
	}
	refs, readTS, err := s.ListUnretiredLeases(ctx, opts.PageSize)
	if err != nil {
		return LeaseCensusResult{}, err
	}
	out.ReadAt = readTS
	if readTS.Before(earliest) {
		out.Refused = true
		out.RefusedReason = "Spanner read timestamp is earlier than one hour after T"
		return out, nil
	}
	out.LeasesListed = len(refs)
	for _, ref := range refs {
		if s.censusBeforeLease != nil {
			s.censusBeforeLease(ref)
		}
		var skipped, raised, found bool
		if opts.Apply {
			skipped, raised, found, err = s.applyCensusLease(ctx, ref, cutoff, txnTimeout)
		} else {
			skipped, raised, found, err = s.checkCensusLease(ctx, ref, cutoff, txnTimeout)
		}
		if err != nil {
			return LeaseCensusResult{}, err
		}
		if skipped {
			out.LeasesSkippedRetired++
			continue
		}
		out.LeasesChecked++
		if raised {
			if opts.Apply {
				out.FloorsRaised++
			} else {
				out.WouldRaiseFloors++
			}
		} else {
			out.FloorsAlreadyAtOrAbove++
		}
		if found {
			out.FoundLeaseIDs = append(out.FoundLeaseIDs, ref.LeaseID)
		}
	}
	slices.Sort(out.FoundLeaseIDs)
	return out, nil
}

// censusSeek reads tr_gateway_authorization_by_lease by the key prefix
// (leaseID, false) and stops at the first row whose stored created_at is
// strictly before cutoff. Reading the index by key needs no emulator-only SQL
// hint and reads only the index. Because tr_gateway_authorization_by_lease
// stores only created_at (not payload or workspace_id) and LeaseCensus takes no
// envelope keys, the census cannot inspect fastpath_envelope or verify that
// lease_id matches the envelope and names an existing, unretired lease here;
// that check runs in BackfillLeaseIDs before LeaseCensus.
func censusSeek(ctx context.Context, txn rowReader, leaseID string, cutoff time.Time) (bool, error) {
	opts := lowPriorityRead(censusOp)
	opts.Index = authByLeaseIndex
	err := txn.ReadWithOptions(ctx, "tr_gateway_authorization", spanner.Key{leaseID, false}.AsPrefix(),
		[]string{"created_at", "authorization_id"}, opts).Do(func(row *spanner.Row) error {
		var createdAt time.Time
		if err := row.Column(0, &createdAt); err != nil {
			return err
		}
		if createdAt.Before(cutoff) {
			return errCensusFound
		}
		return nil
	})
	if errors.Is(err, errCensusFound) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	return false, nil
}

func (s *Store) checkCensusLease(ctx context.Context, ref LeaseRef, cutoff time.Time,
	txnTimeout time.Duration) (skipped, wouldRaise, found bool, err error) {
	txCtx, cancel := context.WithTimeout(ctx, txnTimeout)
	defer cancel()
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	row, err := ro.ReadRowWithOptions(txCtx, "tr_lease", ref.key(), []string{"retire_at", "admit_floor"},
		lowPriorityRead(censusOp))
	if errors.Is(err, spanner.ErrRowNotFound) {
		return true, false, false, nil
	}
	if err != nil {
		return false, false, false, sanitizeOpErr(censusOp, "lease_id", ref.LeaseID, err)
	}
	var retireAt, admitFloor spanner.NullTime
	if err := row.Columns(&retireAt, &admitFloor); err != nil {
		return false, false, false, sanitizeOpErr(censusOp, "lease_id", ref.LeaseID, err)
	}
	if retireAt.Valid {
		return true, false, false, nil
	}
	wouldRaise = !admitFloor.Valid || admitFloor.Time.Before(cutoff)
	found, err = censusSeek(txCtx, ro, ref.LeaseID, cutoff)
	if err != nil {
		return false, false, false, sanitizeOpErr(censusOp, "lease_id", ref.LeaseID, err)
	}
	return false, wouldRaise, found, nil
}

func (s *Store) applyCensusLease(ctx context.Context, ref LeaseRef, cutoff time.Time,
	txnTimeout time.Duration) (skipped, raised, found bool, err error) {
	txCtx, cancel := context.WithTimeout(ctx, txnTimeout)
	defer cancel()
	_, err = s.client.ReadWriteTransactionWithOptions(txCtx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		skipped, raised, found = false, false, false
		if s.censusAttempt != nil {
			if err := s.censusAttempt(ref); err != nil {
				return err
			}
		}
		row, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(), []string{"retire_at", "admit_floor"},
			lowPriorityRead(censusOp))
		if errors.Is(err, spanner.ErrRowNotFound) {
			skipped = true
			return nil
		}
		if err != nil {
			return err
		}
		var retireAt, admitFloor spanner.NullTime
		if err := row.Columns(&retireAt, &admitFloor); err != nil {
			return err
		}
		if retireAt.Valid {
			skipped = true
			return nil
		}
		if !admitFloor.Valid || admitFloor.Time.Before(cutoff) {
			params := ref.params()
			params["cutoff"] = cutoff
			n, err := txn.UpdateWithOptions(ctx, spanner.Statement{
				SQL:    censusRaiseFloorSQL,
				Params: params,
			}, lowPriority(censusOp))
			if err != nil {
				return err
			}
			if n != 1 {
				return errCensusLeaseChanged
			}
			raised = true
		}
		found, err = censusSeek(ctx, txn, ref.LeaseID, cutoff)
		if err != nil {
			return err
		}
		if s.censusAfterSeek != nil {
			if err := s.censusAfterSeek(ref); err != nil {
				return err
			}
		}
		return nil
	}, lowPriorityTxn(censusOp))
	if err != nil {
		if errors.Is(err, errCensusLeaseChanged) {
			return false, false, false, opCodeError(censusOp, "lease_id", ref.LeaseID, "lease_changed")
		}
		return false, false, false, sanitizeOpErr(censusOp, "lease_id", ref.LeaseID, err)
	}
	return skipped, raised, found, nil
}
