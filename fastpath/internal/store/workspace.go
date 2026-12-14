package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/switchsql"
)

// The fast path's switch (docs/design/fast-admission-production-rollout.md,
// W1): a workspace is granted leases only while its row in
// tr_fastpath_workspace says it is enabled. None is by default.

// workspaceEnabled reads the workspace's switch in the transaction: false
// when it has no row.
func workspaceEnabled(ctx context.Context, txn rowReader, workspace string) (bool, error) {
	row, err := txn.ReadRowWithOptions(ctx, "tr_fastpath_workspace", spanner.Key{workspace}, []string{"enabled"},
		&spanner.ReadOptions{RequestTag: tag("grant")})
	if spanner.ErrCode(err) == codes.NotFound {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	var enabled bool
	err = row.Column(0, &enabled)
	return enabled && err == nil, err
}

// SetWorkspace turns the fast path on or off for a workspace, and reports
// how many open leases it revoked. Turning it off revokes every open lease of
// the workspace in the same transaction: each takes no renewal, so it
// expires, drains and closes, and what it admitted still settles; and a grant
// is either before it, its lease then revoked, or after it, and refused.
//
// Turning it off also holds it, in the same transaction, with the reason its
// caller gives (docs/design/fast-admission-widening.md, section 5.6): the
// enabler never turns on a held workspace, so no stop but the enabler's own
// is undone by it. There is no other way to turn a workspace off in Go: a
// new caller holds whether or not it knows of holds. Turning it on removes
// its hold in the same transaction, so a hand enable after a stop is not
// undone either. The writes are the fixture's
// (fastpath/testdata/switch_statements_v1.json), which the enabler reads.
func (s *Store) SetWorkspace(ctx context.Context, workspace string, enabled bool, reason Reason) (int64, time.Time, error) {
	if err := checkWorkspace(workspace); err != nil {
		return 0, time.Time{}, err
	}
	name := switchsql.Enable
	params := map[string]any{"workspace": workspace}
	switch {
	case enabled && reason != (Reason{}):
		return 0, time.Time{}, errors.New("store: turning a workspace on removes its hold and takes no reason")
	case !enabled && reason.Kind != HoldOperator && reason.Kind != HoldWatch:
		return 0, time.Time{}, fmt.Errorf("store: a stop holds with the reason %q or %q, not %q", HoldOperator, HoldWatch,
			reason.Kind)
	case !enabled:
		name = switchsql.Disable
		params["reason"] = reason.Kind
		params["detail"] = spanner.NullString{StringVal: reason.Detail, Valid: reason.Detail != ""}
	}
	op, err := switchOps.Get(name)
	if err != nil {
		return 0, time.Time{}, err
	}
	var revoked int64
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		counts, err := op.Apply(ctx, txn, params, spanner.QueryOptions{RequestTag: tag("switch")})
		revoked = counts["revoked_leases"]
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("switch")})
	if err != nil {
		return 0, time.Time{}, err
	}
	return revoked, resp.CommitTs.UTC(), nil
}

// DisableAll turns the fast path off for every workspace, the one switch
// that empties the allow-list, and reports how many workspaces it turned off
// and how many open leases it revoked: every open lease, in the same
// transaction, so none takes a renewal and none is granted after it.
//
// In the same transaction it writes the fleet hold, the row '*' of
// tr_fastpath_workspace_hold, inserted if absent, and a row of
// tr_fastpath_kill whose key is the commit timestamp, which every switch row
// it turns off keeps as its changed_at (docs/design/fast-admission-
// widening.md, section 5.6). It touches only rows still enabled, so a row
// stopped before keeps its own changed_at. The fleet hold is always written,
// a row already there updated in place, so two kills conflict and never
// share a commit timestamp.
func (s *Store) DisableAll(ctx context.Context) (int64, int64, time.Time, error) {
	var off, revoked int64
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		counts, err := txn.BatchUpdateWithOptions(ctx, []spanner.Statement{
			{SQL: `UPDATE tr_fastpath_workspace SET enabled = FALSE, changed_at = PENDING_COMMIT_TIMESTAMP()
			        WHERE enabled`},
			{SQL: `UPDATE tr_lease SET revoked = TRUE, revoked_at = CURRENT_TIMESTAMP()
			        WHERE state = 'open' AND NOT revoked`},
			{SQL: `UPDATE tr_fastpath_workspace_hold SET reason = 'kill' WHERE workspace_id = @fleet`,
				Params: map[string]any{"fleet": FleetHold}},
		}, spanner.QueryOptions{RequestTag: tag("switch")})
		if err != nil {
			return err
		}
		off, revoked = counts[0], counts[1]
		ms := []*spanner.Mutation{spanner.Insert("tr_fastpath_kill", []string{"kill_at"},
			[]any{spanner.CommitTimestamp})}
		if counts[2] == 0 {
			ms = append(ms, holdRow(FleetHold, holdKill, ""))
		}
		return txn.BufferWrite(ms)
	}, spanner.TransactionOptions{TransactionTag: tag("switch")})
	if err != nil {
		return 0, 0, time.Time{}, err
	}
	return off, revoked, resp.CommitTs.UTC(), nil
}

// EnabledWorkspaces reads, strongly, the workspaces the fast path may grant
// leases for, and the read's timestamp.
func (s *Store) EnabledWorkspaces(ctx context.Context) (map[string]bool, time.Time, error) {
	ro := s.client.Single()
	defer ro.Close()
	out := map[string]bool{}
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT workspace_id FROM tr_fastpath_workspace WHERE enabled`,
	}, spanner.QueryOptions{RequestTag: tag("switch")}).Do(func(row *spanner.Row) error {
		var w string
		if err := row.Column(0, &w); err != nil {
			return err
		}
		out[w] = true
		return nil
	})
	if err != nil {
		return nil, time.Time{}, err
	}
	read, err := readTimestamp(ro)
	return out, read, err
}

// FleetWorkspace is a workspace the fleet audit is due to audit
// (docs/design/fast-admission-widening.md §7): its switch, when the switch
// last changed, and whether it has a lease open or draining.
type FleetWorkspace struct {
	Workspace string
	Enabled   bool
	ChangedAt time.Time
	Leased    bool
}

// FleetDue reads the workspaces the fleet audit is due to audit, in
// workspace order: every row of the switch that is enabled or changed at or
// after since, in one strong read at low priority. Each comes with whether
// it has a lease open or draining, read by the workspace's key in tr_lease,
// never through the leases' state index, so no lease of a workspace that is
// not due is read, and who is due is never found by reading leases.
func (s *Store) FleetDue(ctx context.Context, since time.Time) ([]FleetWorkspace, error) {
	ro := s.client.Single()
	defer ro.Close()
	var out []FleetWorkspace
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT w.workspace_id, w.enabled, w.changed_at,
		             EXISTS (SELECT 1 FROM tr_lease@{FORCE_INDEX=_BASE_TABLE} l
		                      WHERE l.workspace_id = w.workspace_id AND l.state IN ('open', 'draining'))
		        FROM tr_fastpath_workspace w
		       WHERE w.enabled OR w.changed_at >= @since
		       ORDER BY w.workspace_id`,
		Params: map[string]any{"since": since},
	}, lowPriority("fleet-due")).Do(func(row *spanner.Row) error {
		var w FleetWorkspace
		if err := row.Columns(&w.Workspace, &w.Enabled, &w.ChangedAt, &w.Leased); err != nil {
			return err
		}
		w.ChangedAt = w.ChangedAt.UTC()
		out = append(out, w)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// WorkspaceStatus is what turning a workspace off waits for (the production
// rollout's W2), as one read-only snapshot of its rows read by its keys.
type WorkspaceStatus struct {
	Workspace string
	Enabled   bool
	// Open, Revoked, Draining and Closed count its leases by state; Revoked
	// counts the open ones revoked, and ClosedUnretired the closed ones not
	// yet retired.
	Open, Revoked, Draining, Closed, ClosedUnretired int64
	// LeaseReserved is what its leases' donors hold beyond what they
	// booked; CreditReserved, its credit rows' reservations, the leases'
	// and any synchronous holds' together.
	LeaseReserved  int64
	CreditReserved int64
	// PendingPacks are its leases' packs whose work is not done.
	PendingPacks int64
	// Staged are its leases' staged full records not yet dropped: the
	// pending work drops its winners', and its sweep the rest once the
	// lease retires.
	Staged int64
	ReadTS time.Time
}

// Done says whether the workspace is off and nothing of the fast path is
// left of it: no lease open or draining, no closed lease not yet retired,
// nothing its leases' donors hold, no pack's work pending and no staged
// record; and if not, why not. Done stays done: no lease is granted for a
// workspace off, and nothing is staged for a lease once retired, as each of
// its leases is, closed with its work done and no open row naming it.
func (w WorkspaceStatus) Done() (bool, []string) {
	var why []string
	if w.Enabled {
		why = append(why, "it is enabled")
	}
	if w.Open > 0 {
		why = append(why, fmt.Sprintf("%d leases are open, %d of them revoked", w.Open, w.Revoked))
	}
	if w.Draining > 0 {
		why = append(why, fmt.Sprintf("%d leases are draining", w.Draining))
	}
	if w.ClosedUnretired > 0 {
		why = append(why, fmt.Sprintf("%d closed leases are not retired", w.ClosedUnretired))
	}
	if w.LeaseReserved != 0 {
		why = append(why, fmt.Sprintf("its leases' donors hold %d", w.LeaseReserved))
	}
	if w.PendingPacks > 0 {
		why = append(why, fmt.Sprintf("%d packs' work is pending", w.PendingPacks))
	}
	if w.Staged > 0 {
		why = append(why, fmt.Sprintf("%d staged records are not dropped", w.Staged))
	}
	return len(why) == 0, why
}

// WorkspaceStatus reads a workspace's switch, leases, donors, credit rows,
// pending packs and staged records in one read-only transaction, each by the
// workspace's key, the staged records through their index on their lease:
// it scans nothing of another workspace's.
func (s *Store) WorkspaceStatus(ctx context.Context, workspace string) (WorkspaceStatus, error) {
	if workspace == "" {
		return WorkspaceStatus{}, errors.New("store: no workspace")
	}
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	out := WorkspaceStatus{Workspace: workspace}
	w := map[string]any{"w": workspace}
	row, err := ro.ReadRowWithOptions(ctx, "tr_fastpath_workspace", spanner.Key{workspace}, []string{"enabled"},
		&spanner.ReadOptions{RequestTag: tag("status")})
	switch {
	case spanner.ErrCode(err) == codes.NotFound:
	case err != nil:
		return WorkspaceStatus{}, err
	default:
		if err := row.Column(0, &out.Enabled); err != nil {
			return WorkspaceStatus{}, err
		}
	}
	queries := []struct {
		sql  string
		read func(*spanner.Row) error
	}{
		{`SELECT state, revoked, retire_at IS NULL FROM tr_lease WHERE workspace_id = @w`, func(r *spanner.Row) error {
			var state string
			var revoked, unretired bool
			if err := r.Columns(&state, &revoked, &unretired); err != nil {
				return err
			}
			switch state {
			case "open":
				out.Open++
				if revoked {
					out.Revoked++
				}
			case "draining":
				out.Draining++
			default:
				out.Closed++
				if unretired {
					out.ClosedUnretired++
				}
			}
			return nil
		}},
		{`SELECT COALESCE(SUM(allocation - consumed), 0) FROM tr_lease_donor WHERE workspace_id = @w`,
			func(r *spanner.Row) error { return r.Column(0, &out.LeaseReserved) }},
		{`SELECT COALESCE(SUM(reserved), 0) FROM tr_credit_balance WHERE workspace_id = @w`,
			func(r *spanner.Row) error { return r.Column(0, &out.CreditReserved) }},
		{`SELECT COUNT(*) FROM tr_lease_winners WHERE workspace_id = @w AND work_done_at IS NULL`,
			func(r *spanner.Row) error { return r.Column(0, &out.PendingPacks) }},
		{`SELECT COUNT(*) FROM tr_lease_staged@{FORCE_INDEX=tr_lease_staged_by_lease} WHERE workspace_id = @w`,
			func(r *spanner.Row) error { return r.Column(0, &out.Staged) }},
	}
	for _, q := range queries {
		err := ro.QueryWithOptions(ctx, spanner.Statement{SQL: q.sql, Params: w},
			spanner.QueryOptions{RequestTag: tag("status")}).Do(q.read)
		if err != nil {
			return WorkspaceStatus{}, err
		}
	}
	out.ReadTS, err = readTimestamp(ro)
	return out, err
}

// KeptLease is a workspace's closed lease not yet retired, with the
// authorization id of an open row that keeps it, if any.
type KeptLease struct {
	LeaseID             string `json:"lease_id"`
	OpenAuthorizationID string `json:"open_authorization_id,omitempty"`
}

// WorkspaceKeptLeases reads up to limit of a workspace's closed leases not
// yet retired, in lease id order, each with the authorization id of an open
// row that keeps it, if any, in one strong read-only transaction. It reads
// the workspace's leases by its key and each lease's open row through
// tr_gateway_authorization_by_lease, and reports whether more closed leases
// are not yet retired.
func (s *Store) WorkspaceKeptLeases(ctx context.Context, workspace string, limit int) ([]KeptLease, bool, error) {
	if workspace == "" {
		return nil, false, errors.New("store: no workspace")
	}
	if limit < 1 {
		return nil, false, errors.New("store: limit must be positive")
	}
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	return workspaceKeptLeases(ctx, ro, workspace, limit)
}

// WorkspaceKeptLeasesAt reads the same kept-lease details as
// WorkspaceKeptLeases at the exact snapshot timestamp at (for example
// WorkspaceStatus.ReadTS), so the count and details come from one snapshot.
func (s *Store) WorkspaceKeptLeasesAt(ctx context.Context, workspace string, limit int, at time.Time) ([]KeptLease, bool, error) {
	if workspace == "" {
		return nil, false, errors.New("store: no workspace")
	}
	if limit < 1 {
		return nil, false, errors.New("store: limit must be positive")
	}
	if at.IsZero() {
		return nil, false, errors.New("store: no read timestamp")
	}
	ro := s.client.ReadOnlyTransaction().WithTimestampBound(spanner.ReadTimestamp(at))
	defer ro.Close()
	return workspaceKeptLeases(ctx, ro, workspace, limit)
}

func workspaceKeptLeases(ctx context.Context, ro *spanner.ReadOnlyTransaction, workspace string, limit int) ([]KeptLease, bool, error) {
	var ids []string
	err := ro.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT lease_id FROM tr_lease
		       WHERE workspace_id = @w AND state = 'closed' AND retire_at IS NULL
		       ORDER BY lease_id LIMIT @limit`,
		Params: map[string]any{"w": workspace, "limit": int64(limit + 1)},
	}, spanner.QueryOptions{RequestTag: tag("status")}).Do(func(row *spanner.Row) error {
		var id string
		if err := row.Column(0, &id); err != nil {
			return err
		}
		ids = append(ids, id)
		return nil
	})
	if err != nil {
		return nil, false, err
	}
	more := len(ids) > limit
	if more {
		ids = ids[:limit]
	}
	out := make([]KeptLease, 0, len(ids))
	for _, id := range ids {
		authID, _, err := openRowForLease(ctx, ro, id, "status")
		if err != nil {
			return nil, false, err
		}
		out = append(out, KeptLease{LeaseID: id, OpenAuthorizationID: authID})
	}
	return out, more, nil
}

// Booked is what a workspace has booked on its credit rows, all told: the
// sum of their total_usage, read by the workspace's key in a strong read.
func (s *Store) Booked(ctx context.Context, workspace string) (int64, error) {
	if workspace == "" {
		return 0, errors.New("store: no workspace")
	}
	var booked int64
	err := s.client.Single().QueryWithOptions(ctx, spanner.Statement{
		SQL:    `SELECT COALESCE(SUM(total_usage), 0) FROM tr_credit_balance WHERE workspace_id = @w`,
		Params: map[string]any{"w": workspace},
	}, spanner.QueryOptions{RequestTag: tag("booked")}).Do(func(r *spanner.Row) error { return r.Column(0, &booked) })
	return booked, err
}
