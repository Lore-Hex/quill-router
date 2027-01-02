package store

import (
	"context"
	"errors"
	"fmt"
	"math"
	"math/big"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
)

// Owner names the process that owns a lease: its node, and the epoch the
// node took when it started (Join).
type Owner struct {
	Node  string
	Epoch int64
}

// Refusal says why the store refused an operation; "" is no refusal.
type Refusal string

// Why a grant is refused (§4.2, §4.7, §4.11).
const (
	RefusedNotEnabled Refusal = "the workspace is not enabled for the fast path"
	RefusedRevoked    Refusal = "the lease was granted and is revoked or no longer open since"
	RefusedInDebt     Refusal = "the workspace is in debt"
	RefusedPaused     Refusal = "the workspace's billing is paused"
	RefusedTier       Refusal = "the workspace is below the tier that allows leases"
	// RefusedTierAllowance: the workspace is at or above the required tier,
	// and its tier's allowance is 0, none (Config.AllowanceAt).
	RefusedTierAllowance Refusal = "the workspace's tier has no allowance for leases"
	RefusedAllowance     Refusal = "the lease would take the workspace's exposure past its allowance"
	RefusedFloor         Refusal = "the lease would leave less headroom outside leases than the floor"
	RefusedLeaseID       Refusal = "the lease ID is another lease's"
	RefusedNotServing    Refusal = "the owner is not a member serving at that epoch"
)

// GrantRequest asks for a lease of Amount, L, for a workspace's shard. The
// caller mints LeaseID, so that a grant retried after an unknown outcome
// finds its lease.
type GrantRequest struct {
	Workspace        string
	LeaseID          string
	Region           string
	WorkspaceShard   int64
	Owner            Owner
	Amount           int64
	KeyStatusVersion int64
}

// Donor is a credit shard a lease's allocation was reserved on.
type Donor struct {
	Shard      int64
	Allocation int64
}

// GrantResult is a grant's outcome: refused and why, with nothing else set,
// as the other refusals answer; or the lease's expiry and donors. CommitTS
// is the grant's commit, or for a retry that found its lease, the retry's.
type GrantResult struct {
	Refused  Refusal
	Expiry   time.Time
	Donors   []Donor
	CommitTS time.Time
	// Headroom is, with RefusedAllowance or RefusedFloor, the workspace's
	// signed headroom outside leases that the refusal read, saturated to
	// int64: what the synchronous path could still hold. The owner reads
	// it to tell a starved shard (owner/starved.go) from one whose ask was
	// only larger than the request.
	Headroom int64
}

// Grant grants a lease in one read-write transaction, never on a request's
// path (§4.2). It reads the workspace's leases and then its credit rows under
// the range lock those reads take, so two regions' grants cannot both pass, and
// refuses an owner that is not a member serving at the epoch named, read in
// the transaction, so a grant and its owner's leaving are one before the
// other and a node leaving owns no lease granted after (NodeStatus); it
// refuses a workspace that is marked in debt, paused, latched, below
// Config.RequiredTier or at a tier with no allowance; a lease that would take
// the workspace's exposure past its tier's allowance (Config.AllowanceAt);
// and one that would leave its signed headroom less than Config.Floor.
// Otherwise it reserves L on donor shards in ascending order, each up to its
// headroom, and writes the lease, its donors and an expiry
// Config.Window past Spanner's time. A refused grant writes nothing.
//
// From its read of the credit rows to its commit it holds a shared lock on
// every credit row of the workspace, which everything that reserves or
// settles on one of them waits for, so its caller bounds it with ctx (the
// owner's GrantDeadline). A grant whose context ends rolls back; one whose
// commit was under way then may have landed, and the same request, asked
// again, finds its lease.
func (s *Store) Grant(ctx context.Context, req GrantRequest) (GrantResult, error) {
	if req.Workspace == "" || req.LeaseID == "" || req.Region == "" || req.Owner.Node == "" || req.Amount <= 0 {
		return GrantResult{}, errors.New("store: a grant needs a workspace, lease ID, region, owner and positive amount")
	}
	var out GrantResult
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = GrantResult{}
		existing, err := readGranted(ctx, txn, req)
		if err != nil || existing != nil {
			if existing != nil {
				out = *existing
			}
			return err
		}
		// The owner first: a node marked leaving, or started again since,
		// takes no lease, so a grant it asked for and a status that found
		// it owning none cannot cross.
		if serving, err := memberServing(ctx, txn, req.Owner); err != nil || !serving {
			if !serving {
				out.Refused = RefusedNotServing
			}
			return err
		}
		// Then the switch: no lease for a workspace not enabled, read in
		// this transaction, so a grant and its workspace's disabling are
		// one before the other.
		if enabled, err := workspaceEnabled(ctx, txn, req.Workspace); err != nil || !enabled {
			if !enabled {
				out.Refused = RefusedNotEnabled
			}
			return err
		}
		// The workspace's leases before its credit rows: the order every
		// other writer of the two takes them in (a commit, a close, a
		// shortfall, an append and a reap each write their lease's row,
		// then its donors' credit rows). So a grant and a commit never each
		// hold what the other asks for next, and a grant that waits for a
		// lease row a commit is writing holds no credit row meanwhile: read
		// the other way round, it held every credit row of the workspace
		// shared for as long as it waited, and each synchronous authorize
		// and settle of the workspace waited behind it (2026-11-26). The
		// refusals are weighed as before, the credit rows' first.
		exposure, err := readExposure(ctx, txn, req.Workspace)
		if err != nil {
			return err
		}
		rows, err := readCreditRows(ctx, txn, req.Workspace, "grant")
		if err != nil {
			return err
		}
		signed, tier, refused := s.rowsRefuse(rows)
		if refused != "" {
			out.Refused = refused
			return nil
		}
		// Compared so nothing wraps: the tier's allowance is positive, or
		// rowsRefuse refused it, and L is, so their difference fits; the
		// signed sum is exact.
		allowance := s.cfg.AllowanceAt(tier)
		floor := new(big.Int).Add(big.NewInt(s.cfg.Floor), big.NewInt(req.Amount))
		switch {
		case exposure > allowance-req.Amount:
			out.Refused = RefusedAllowance
		case signed.Cmp(floor) < 0:
			out.Refused = RefusedFloor
		}
		if out.Refused != "" {
			out.Headroom = saturated(signed)
			return nil
		}
		// Unmarked, no row is negative, so the signed sum is the positive
		// headroom, and the floor check left at least L of it.
		left := req.Amount
		for shard, h := range rows.headroom {
			if left == 0 {
				break
			}
			if h <= 0 {
				continue
			}
			x := min(h, left)
			ok, err := reserve(ctx, txn, req.Workspace, int64(shard), x, "grant")
			if err != nil {
				return err
			}
			if !ok {
				return fmt.Errorf("%w: donor %s/%d", ErrCreditRowsChanged, req.Workspace, shard)
			}
			out.Donors = append(out.Donors, Donor{Shard: int64(shard), Allocation: x})
			left -= x
		}
		if left != 0 {
			return fmt.Errorf("store: the donors of %s held %d less than the floor check found", req.Workspace, left)
		}
		iter := txn.QueryWithOptions(ctx, spanner.Statement{
			SQL: `INSERT INTO tr_lease (workspace_id, lease_id, region, workspace_shard, owner_node, owner_epoch, state,
			                           granted, allocation, expiry, key_status_version)
			      VALUES (@w, @l, @region, @wshard, @node, @epoch, 'open', @amount, @amount,
			              TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL @window MICROSECOND), @ksv)
			      THEN RETURN expiry`,
			Params: map[string]any{"w": req.Workspace, "l": req.LeaseID, "region": req.Region, "wshard": req.WorkspaceShard,
				"node": req.Owner.Node, "epoch": req.Owner.Epoch, "amount": req.Amount,
				"window": s.cfg.Window.Microseconds(), "ksv": req.KeyStatusVersion},
		}, spanner.QueryOptions{RequestTag: tag("grant")})
		if err := iter.Do(func(row *spanner.Row) error { return row.Column(0, &out.Expiry) }); err != nil {
			if spanner.ErrCode(err) == codes.AlreadyExists {
				// The ID is a lease in another workspace (tr_lease_by_id).
				out = GrantResult{Refused: RefusedLeaseID}
				return errRollback
			}
			return err
		}
		mutations := make([]*spanner.Mutation, 0, len(out.Donors))
		for _, d := range out.Donors {
			mutations = append(mutations, spanner.Insert("tr_lease_donor",
				[]string{"workspace_id", "lease_id", "credit_shard", "allocation"},
				[]any{req.Workspace, req.LeaseID, d.Shard, d.Allocation}))
		}
		return txn.BufferWrite(mutations)
	}, spanner.TransactionOptions{TransactionTag: tag("grant")})
	if errors.Is(err, errRollback) {
		return out, nil
	}
	if err != nil {
		return GrantResult{}, err
	}
	// A refusal found before any write commits an empty transaction, whose
	// timestamp is no grant's.
	if out.Refused == "" {
		out.CommitTS = resp.CommitTs.UTC()
	}
	return out, nil
}

// memberServing reads whether the owner's node is a member serving at the
// owner's epoch (tr_fastpath_member), in the transaction.
func memberServing(ctx context.Context, txn *spanner.ReadWriteTransaction, who Owner) (bool, error) {
	row, err := txn.ReadRowWithOptions(ctx, "tr_fastpath_member", spanner.Key{who.Node}, []string{"state", "epoch"},
		&spanner.ReadOptions{RequestTag: tag("grant")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	var state string
	var epoch int64
	if err := row.Columns(&state, &epoch); err != nil {
		return false, err
	}
	return state == Serving && epoch == who.Epoch, nil
}

// errRollback ends a transaction whose outcome is a refusal found after a
// write, so the write is rolled back.
var errRollback = errors.New("store: rolled back")

// readGranted finds a lease the request's ID already names in its
// workspace: the request's own lease, granted by an earlier attempt of the
// same request, or another's, which refuses it. A retry is the same request
// only if it asks for the same lease: owner and epoch, amount, region,
// workspace shard and key-status version alike.
func readGranted(ctx context.Context, txn *spanner.ReadWriteTransaction, req GrantRequest) (*GrantResult, error) {
	row, err := txn.ReadRowWithOptions(ctx, "tr_lease", spanner.Key{req.Workspace, req.LeaseID},
		[]string{"owner_node", "owner_epoch", "granted", "region", "workspace_shard", "key_status_version", "expiry",
			"state", "revoked"},
		&spanner.ReadOptions{RequestTag: tag("grant")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var node, region, state string
	var epoch, granted, shard, ksv int64
	var revoked bool
	var out GrantResult
	if err := row.Columns(&node, &epoch, &granted, &region, &shard, &ksv, &out.Expiry, &state, &revoked); err != nil {
		return nil, err
	}
	if node != req.Owner.Node || epoch != req.Owner.Epoch || granted != req.Amount || region != req.Region ||
		shard != req.WorkspaceShard || ksv != req.KeyStatusVersion {
		return &GrantResult{Refused: RefusedLeaseID}, nil
	}
	// A retry finds its lease revoked, by a stop of its workspace since, or
	// no longer open: the owner must not take it up to admit under, so it is
	// refused, and the lease expires, drains and closes by itself.
	if revoked || state != "open" {
		return &GrantResult{Refused: RefusedRevoked}, nil
	}
	iter := txn.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT credit_shard, allocation FROM tr_lease_donor
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY credit_shard`,
		Params: map[string]any{"w": req.Workspace, "l": req.LeaseID},
	}, spanner.QueryOptions{RequestTag: tag("grant")})
	err = iter.Do(func(row *spanner.Row) error {
		var d Donor
		if err := row.Columns(&d.Shard, &d.Allocation); err != nil {
			return err
		}
		if d.Shard < 0 || d.Shard >= MaxCreditShards {
			return errTooManyCreditShards
		}
		out.Donors = append(out.Donors, d)
		return nil
	})
	return &out, err
}

// readExposure is the workspace's exposure (§4.2): each open or draining
// lease's remaining allocation, never below zero, summed lease by lease,
// except that a draining lease whose open holds an applied list has named
// counts those holds' estimates. It reads every lease of the workspace,
// not through an index, so the range it locks is the workspace's.
func readExposure(ctx context.Context, txn *spanner.ReadWriteTransaction, workspace string) (int64, error) {
	listed := map[string]bool{}
	var exposure int64
	iter := txn.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, state, allocation - consumed, holds_listed_seq IS NOT NULL
		        FROM tr_lease WHERE workspace_id = @w`,
		Params: map[string]any{"w": workspace},
	}, spanner.QueryOptions{RequestTag: tag("grant")})
	err := iter.Do(func(row *spanner.Row) error {
		var lease, state string
		var remaining int64
		var holdsListed bool
		if err := row.Columns(&lease, &state, &remaining, &holdsListed); err != nil {
			return err
		}
		switch {
		case state == "draining" && holdsListed:
			listed[lease] = true
		case state == "open" || state == "draining":
			exposure = addSaturating(exposure, max(remaining, 0))
		}
		return nil
	})
	if err != nil || len(listed) == 0 {
		return exposure, err
	}
	iter = txn.QueryWithOptions(ctx, spanner.Statement{
		SQL:    `SELECT lease_id, estimate FROM tr_lease_hold WHERE workspace_id = @w`,
		Params: map[string]any{"w": workspace},
	}, spanner.QueryOptions{RequestTag: tag("grant")})
	err = iter.Do(func(row *spanner.Row) error {
		var lease string
		var estimate int64
		if err := row.Columns(&lease, &estimate); err != nil {
			return err
		}
		if listed[lease] {
			exposure = addSaturating(exposure, max(estimate, 0))
		}
		return nil
	})
	return exposure, err
}

// addSaturating adds two amounts that are not negative, stopping at the
// largest int64 rather than wrapping: an exposure that large refuses any
// grant.
func addSaturating(a, b int64) int64 {
	if b > math.MaxInt64-a {
		return math.MaxInt64
	}
	return a + b
}

func anyTrue(values []bool) bool {
	for _, v := range values {
		if v {
			return true
		}
	}
	return false
}

// rowsRefuse is the refusal the credit rows alone give a grant, before its
// amount is weighed, the rows' signed headroom, and the workspace's tier, the
// least of its rows' with a latched row at zero: the debt mark, a pause, the
// tier below the tier a lease needs, or a tier with no allowance.
func (s *Store) rowsRefuse(rows creditRows) (*big.Int, int64, Refusal) {
	signed := new(big.Int)
	tier := rows.tier()
	for _, h := range rows.headroom {
		signed.Add(signed, big.NewInt(h))
	}
	switch {
	case rows.marked():
		return signed, tier, RefusedInDebt
	case anyTrue(rows.paused):
		return signed, tier, RefusedPaused
	case tier < s.cfg.RequiredTier:
		return signed, tier, RefusedTier
	case s.cfg.AllowanceAt(tier) == 0:
		return signed, tier, RefusedTierAllowance
	}
	return signed, tier, ""
}

// GrantReadiness says why a grant to the workspace would be refused before
// any amount is weighed, read only: the switch, then the rows' refusals
// (rowsRefuse), the tier's allowance among them, then the floor, which the rows' headroom together must be
// above for a lease of anything. It is "" for a workspace a grant could
// reach: the load generator asks before it starts (rollout P1), so a run
// against a workspace not enabled, not funded or below the tier never
// starts.
func (s *Store) GrantReadiness(ctx context.Context, workspace string) (Refusal, error) {
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	enabled, err := workspaceEnabled(ctx, ro, workspace)
	if err != nil {
		return "", err
	}
	if !enabled {
		return RefusedNotEnabled, nil
	}
	rows, err := readCreditRows(ctx, ro, workspace, "readiness")
	if err != nil {
		return "", err
	}
	signed, _, refused := s.rowsRefuse(rows)
	if refused != "" {
		return refused, nil
	}
	if signed.Cmp(big.NewInt(s.cfg.Floor)) <= 0 {
		return RefusedFloor, nil
	}
	return "", nil
}

// Sums is a workspace's money as its rows sum it, read in one snapshot, for
// an audit against what the operator knows of the workspace and no row
// does: what funded it, and whether anything but leases spent from it.
type Sums struct {
	// Credits, Usage and Reserved are the credit rows' columns summed over
	// the shards.
	Credits, Usage, Reserved int64
	// Leases counts the workspace's leases by state.
	Leases map[string]int64
	// Consumed and FaultUsage are summed over every lease, in any state:
	// what the leases booked on their donors, and past them.
	Consumed, FaultUsage int64
}

// ErrSumsPastInt64 is an audit whose sums do not fit int64: the rows are
// read, and the answer is not a number the audit can give.
var ErrSumsPastInt64 = errors.New("store: the audit's sums are past int64")

// AuditSums reads a workspace's sums, exactly: Spanner sums each query's
// rows in int64 and errors past it, and the sums over the queries are
// taken in big integers, so no wrapped total is answered.
func (s *Store) AuditSums(ctx context.Context, workspace string) (Sums, error) {
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	params := map[string]any{"w": workspace}
	out := Sums{Leases: map[string]int64{}}
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT COALESCE(SUM(total_credits), 0), COALESCE(SUM(total_usage), 0), COALESCE(SUM(reserved), 0)
		        FROM tr_credit_balance WHERE workspace_id = @w`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		return row.Columns(&out.Credits, &out.Usage, &out.Reserved)
	})
	if err != nil {
		return Sums{}, err
	}
	consumed, fault := new(big.Int), new(big.Int)
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT state, COUNT(*), COALESCE(SUM(consumed), 0), COALESCE(SUM(fault_usage), 0)
		        FROM tr_lease WHERE workspace_id = @w GROUP BY state`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var state string
		var n, c, f int64
		if err := row.Columns(&state, &n, &c, &f); err != nil {
			return err
		}
		out.Leases[state] = n
		consumed.Add(consumed, big.NewInt(c))
		fault.Add(fault, big.NewInt(f))
		return nil
	})
	if err != nil {
		return Sums{}, err
	}
	if !consumed.IsInt64() || !fault.IsInt64() || !new(big.Int).Add(consumed, fault).IsInt64() {
		return Sums{}, ErrSumsPastInt64
	}
	out.Consumed, out.FaultUsage = consumed.Int64(), fault.Int64()
	return out, nil
}

// CheckBookedUsage reads a workspace's credit rows, its leases' donors and
// its leases in one snapshot, and returns each credit shard whose usage is
// below what the leases still there booked on it: each donor's consumption
// on its shard, and each lease's fault usage on its first donor's, the
// lowest shard of its donors, where the store books a charge past the
// allocation (§4.7; money.go). A booking raises usage on the shard whose
// reservation it reduces, and the fast path only raises usage, so a shard
// below that bound has usage booked elsewhere or lost. Retirement of a
// lease's rows only lowers the bound. The bound is the donors', so each
// lease still there, closed ones too, has its donors' consumption held to
// its row's first: a donor's consumption lost would lower the bound with
// it (CheckIdentity holds the live leases alone).
func (s *Store) CheckBookedUsage(ctx context.Context, workspace string) ([]string, error) {
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	params := map[string]any{"w": workspace}
	var usage []int64
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT shard, total_usage FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var shard, u int64
		if err := row.Columns(&shard, &u); err != nil {
			return err
		}
		if shard != int64(len(usage)) {
			return ErrCreditRowsIncomplete
		}
		usage = append(usage, u)
		return nil
	})
	if err != nil {
		return nil, err
	}
	if len(usage) == 0 {
		return nil, ErrCreditRowsIncomplete
	}
	booked := make([]*big.Int, len(usage))
	for i := range booked {
		booked[i] = new(big.Int)
	}
	var problems []string
	first := map[string]int64{}
	donors := map[string]*big.Int{}
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, credit_shard, consumed FROM tr_lease_donor WHERE workspace_id = @w
		       ORDER BY lease_id, credit_shard`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var lease string
		var shard, consumed int64
		if err := row.Columns(&lease, &shard, &consumed); err != nil {
			return err
		}
		if donors[lease] == nil {
			donors[lease] = new(big.Int)
		}
		donors[lease].Add(donors[lease], big.NewInt(consumed))
		if shard < 0 || shard >= int64(len(booked)) {
			problems = append(problems, fmt.Sprintf("lease %s has a donor on shard %d, which has no row", lease, shard))
			return nil
		}
		if _, ok := first[lease]; !ok {
			first[lease] = shard
		}
		booked[shard].Add(booked[shard], big.NewInt(consumed))
		return nil
	})
	if err != nil {
		return nil, err
	}
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, consumed, fault_usage FROM tr_lease WHERE workspace_id = @w ORDER BY lease_id`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var lease string
		var consumed, fault int64
		if err := row.Columns(&lease, &consumed, &fault); err != nil {
			return err
		}
		d := donors[lease]
		if d == nil {
			d = new(big.Int)
		}
		if d.Cmp(big.NewInt(consumed)) != 0 {
			problems = append(problems, fmt.Sprintf("lease %s's donors consumed %s, and its row books %d on them", lease, d,
				consumed))
		}
		if fault == 0 {
			return nil
		}
		shard, ok := first[lease]
		if !ok {
			problems = append(problems, fmt.Sprintf("lease %s booked %d past its donors, and has none", lease, fault))
			return nil
		}
		booked[shard].Add(booked[shard], big.NewInt(fault))
		return nil
	})
	if err != nil {
		return nil, err
	}
	for shard, u := range usage {
		if big.NewInt(u).Cmp(booked[shard]) < 0 {
			problems = append(problems, fmt.Sprintf("shard %d books %d of usage, below the %s its retained leases booked on it",
				shard, u, booked[shard]))
		}
	}
	return problems, nil
}

// LeaseBooking is a lease's row as the winners check compares it with the
// lease's packs: its version, whether it is closed, and what it booked, on
// its donors and past them. Every commit raises the version, and a closed
// lease takes none, so one read closed at a version already checked holds
// nothing the check has not read.
type LeaseBooking struct {
	LeaseID                       string
	Closed                        bool
	Version, Consumed, FaultUsage int64
}

// LeaseBookings reads the workspace's leases still there, closed ones too, by
// their ID.
func (s *Store) LeaseBookings(ctx context.Context, workspace string) ([]LeaseBooking, error) {
	ro := s.client.Single()
	var out []LeaseBooking
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, state = 'closed', commit_version, consumed, fault_usage FROM tr_lease
		       WHERE workspace_id = @w ORDER BY lease_id`,
		Params: map[string]any{"w": workspace}},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var l LeaseBooking
		if err := row.Columns(&l.LeaseID, &l.Closed, &l.Version, &l.Consumed, &l.FaultUsage); err != nil {
			return err
		}
		out = append(out, l)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// CheckWinners reads every retained pack of the workspace's leases, in one
// snapshot with the leases' rows, and returns each way they disagree: an
// authorization a lease decided twice (a terminal's winner is stored once
// per authorization, in one pack, and a second is a booking made again), and
// a lease whose winners' charges do not sum to what it booked, on its donors
// and past them. The auditor books a won record's charge with its winner
// (internal/auditor/member.go), a drain row's and a reap's alike, and a
// commit writes the booking and its pack together, so the sums agree for
// every lease still there: the packs are retained with their lease, seven
// days past its retirement. It reads a week of the workspace's settles, so what
// it takes grows with them: the fleet audit reads the leases named, by
// CheckLeaseWinners.
func (s *Store) CheckWinners(ctx context.Context, workspace string) ([]string, error) {
	return s.checkWinners(ctx, "", map[string]any{"w": workspace})
}

// CheckLeaseWinners is CheckWinners for the workspace's leases named alone,
// read by their keys: nothing for none, and nothing for a lease that is not
// there.
func (s *Store) CheckLeaseWinners(ctx context.Context, workspace string, leases []string) ([]string, error) {
	if len(leases) == 0 {
		return nil, nil
	}
	return s.checkWinners(ctx, " AND lease_id IN UNNEST(@leases)", map[string]any{"w": workspace, "leases": leases})
}

// checkWinners is both checks: which is the condition on the leases' IDs,
// the same on their packs and their rows, whose parameters are params. The
// problems found before a read that fails are returned with its error.
func (s *Store) checkWinners(ctx context.Context, which string, params map[string]any) ([]string, error) {
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	type first struct {
		version int64
		kind    string
	}
	decided := map[string]map[string]first{}
	charged := map[string]*big.Int{}
	var problems []string
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, commit_version, pack, winner_count FROM tr_lease_winners WHERE workspace_id = @w` +
			which + ` ORDER BY lease_id, commit_version`, Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var lease string
		var version, winnerCount int64
		var body []byte
		if err := row.Columns(&lease, &version, &body, &winnerCount); err != nil {
			return err
		}
		winners, err := decodePackStrict(body, winnerCount)
		if err != nil {
			return fmt.Errorf("store: pack %d of lease %s: %w", version, lease, err)
		}
		if decided[lease] == nil {
			decided[lease] = map[string]first{}
		}
		if charged[lease] == nil {
			charged[lease] = new(big.Int)
		}
		for _, w := range winners {
			charged[lease].Add(charged[lease], big.NewInt(w.Charge))
			if prev, ok := decided[lease][w.AuthorizationID]; ok {
				problems = append(problems, fmt.Sprintf("lease %s decides authorization %s twice: %s in pack %d and %s in pack %d",
					lease, w.AuthorizationID, prev.kind, prev.version, w.Kind, version))
				continue
			}
			decided[lease][w.AuthorizationID] = first{version, w.Kind}
		}
		return nil
	})
	if err != nil {
		return problems, err
	}
	err = ro.QueryWithOptions(ctx, spanner.Statement{
		SQL:    `SELECT lease_id, consumed, fault_usage FROM tr_lease WHERE workspace_id = @w` + which + ` ORDER BY lease_id`,
		Params: params},
		lowPriority("audit")).Do(func(row *spanner.Row) error {
		var lease string
		var consumed, fault int64
		if err := row.Columns(&lease, &consumed, &fault); err != nil {
			return err
		}
		sum := charged[lease]
		if sum == nil {
			sum = new(big.Int)
		}
		if booked := new(big.Int).Add(big.NewInt(consumed), big.NewInt(fault)); sum.Cmp(booked) != 0 {
			problems = append(problems, fmt.Sprintf("lease %s's retained packs charge %s, and its rows book %s "+
				"(%d on the donors and %d past them)", lease, sum, booked, consumed, fault))
		}
		return nil
	})
	if err != nil {
		return problems, err
	}
	return problems, nil
}

// CheckHolds reads every open hold of the workspace's leases, by the first part
// of tr_lease_hold's primary key, and returns each one that a commit would
// refuse to write or the auditor could not reap. The second is a hold whose
// running charge is below 0, one whose reap would have a record id past its
// column's 64 characters, or one with no snapshot that no hand-off listed: an
// auditor stores a hold from a heartbeat, with its snapshot, or from a
// hand-off, listed.
func (s *Store) CheckHolds(ctx context.Context, workspace string) ([]string, error) {
	var problems []string
	err := s.client.Single().QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id, authorization_id, estimate, ceiling, listed, snapshot_seq, snapshot_hash,
		             snapshot_usage, running_charge, snapshot_owner_seq, reap_basis
		        FROM tr_lease_hold WHERE workspace_id = @w ORDER BY lease_id, authorization_id`,
		Params: map[string]any{"w": workspace}}, lowPriority("audit")).Do(func(row *spanner.Row) error {
		var lease string
		var h HoldRow
		if err := row.Columns(&lease, &h.AuthorizationID, &h.Estimate, &h.Ceiling, &h.Listed, &h.SnapshotSeq,
			&h.SnapshotHash, &h.SnapshotUsage, &h.RunningCharge, &h.SnapshotOwnerSeq, &h.ReapBasis); err != nil {
			return err
		}
		why := h.problem()
		switch {
		case why != "":
		case h.RunningCharge.Int64 < 0:
			why = "has a running charge below 0"
		case len("reap-"+h.AuthorizationID) > 64:
			why = "has an authorization too long for its reap's record"
		case !h.Listed && !h.SnapshotOwnerSeq.Valid:
			why = "has no snapshot, and no hand-off listed it"
		}
		if why != "" {
			problems = append(problems, fmt.Sprintf("lease %s's hold %s %s", lease, h.AuthorizationID, why))
		}
		return nil
	})
	return problems, err
}

// saturated is v as an int64, the nearest bound when it does not fit.
func saturated(v *big.Int) int64 {
	switch {
	case v.IsInt64():
		return v.Int64()
	case v.Sign() > 0:
		return math.MaxInt64
	}
	return math.MinInt64
}
