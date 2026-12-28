package store

import (
	"context"
	"errors"
	"maps"
	"sort"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
	"github.com/Lore-Hex/quill-router/fastpath/schema"
)

// TestSchemaIsAsWritten: the emulator holds fastpath.sql's tables, with their
// parents, cascades and deletion policies, and its indexes.
func TestSchemaIsAsWritten(t *testing.T) {
	spikeStore(t)
	ctx := context.Background()
	tables := map[string]string{}
	iter := shared.Single().Query(ctx, spanner.Statement{SQL: `
		SELECT TABLE_NAME, COALESCE(PARENT_TABLE_NAME, ''), COALESCE(ON_DELETE_ACTION, ''),
		       COALESCE(ROW_DELETION_POLICY_EXPRESSION, '')
		  FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = ''`})
	err := iter.Do(func(row *spanner.Row) error {
		var name, parent, onDelete, policy string
		if err := row.Columns(&name, &parent, &onDelete, &policy); err != nil {
			return err
		}
		tables[name] = strings.Join([]string{parent, onDelete, policy}, " | ")
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"tr_credit_balance":               " |  | ",
		"tr_key_limit":                    " |  | ",
		"tr_reservation":                  " |  | ",
		"tr_gateway_authorization":        " |  | ",
		"tr_generation":                   " |  | ",
		"tr_settle_outbox":                " |  | ",
		"tr_operational_analytics_outbox": " |  | ",
		"tr_analytics_outbox":             " |  | ",
		"tr_entities":                     " |  | ",
		"tr_lease":                        " |  | OLDER_THAN(retire_at, INTERVAL 7 DAY)",
		"tr_lease_donor":                  "tr_lease | CASCADE | ",
		"tr_lease_hold":                   "tr_lease | CASCADE | ",
		"tr_lease_winners":                "tr_lease | CASCADE | ",
		"tr_lease_drain":                  "tr_lease | CASCADE | ",
		"tr_lease_handoff":                "tr_lease | CASCADE | ",
		"tr_lease_record":                 " |  | OLDER_THAN(written_at, INTERVAL 30 DAY)",
		"tr_lease_staged":                 " |  | ",
		"tr_lease_quarantine":             " |  | ",
		"tr_settle_followup":              " |  | OLDER_THAN(expires_at, INTERVAL 0 DAY)",
		"tr_fastpath_member":              " |  | ",
		"tr_fastpath_workspace":           " |  | ",
		"tr_fastpath_edge_decide":         " |  | ",
		"tr_fastpath_workspace_hold":      " |  | ",
		"tr_fastpath_kill":                " |  | ",
	}
	if len(tables) != len(want) {
		t.Errorf("the database has tables %v", tables)
	}
	for name, w := range want {
		if got := tables[name]; got != w {
			t.Errorf("%s: parent | on delete | deletion policy is %q, want %q", name, got, w)
		}
	}
	var indexes []string
	iter = shared.Single().Query(ctx, spanner.Statement{SQL: `
		SELECT CONCAT(INDEX_NAME, ' ON ', TABLE_NAME, ' IN ', COALESCE(PARENT_TABLE_NAME, ''),
		              IF(IS_UNIQUE, ' UNIQUE', ''), IF(IS_NULL_FILTERED, ' NULL_FILTERED', ''))
		  FROM INFORMATION_SCHEMA.INDEXES WHERE TABLE_SCHEMA = '' AND INDEX_TYPE = 'INDEX'`})
	err = iter.Do(func(row *spanner.Row) error {
		var index string
		if err := row.Columns(&index); err != nil {
			return err
		}
		indexes = append(indexes, index)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	sort.Strings(indexes)
	wantIndexes := "tr_gateway_authorization_by_lease ON tr_gateway_authorization IN  NULL_FILTERED, " +
		"tr_gateway_authorization_by_mark ON tr_gateway_authorization IN  NULL_FILTERED, " +
		"tr_gateway_authorization_by_zero_reap ON tr_gateway_authorization IN  NULL_FILTERED, " +
		"tr_generation_by_end ON tr_generation IN , " +
		"tr_lease_by_id ON tr_lease IN  UNIQUE, tr_lease_by_owner ON tr_lease IN , " +
		"tr_lease_by_retirement ON tr_lease IN , tr_lease_by_state ON tr_lease IN , " +
		"tr_lease_drain_by_commit ON tr_lease_drain IN tr_lease, " +
		"tr_lease_staged_by_lease ON tr_lease_staged IN , tr_lease_winners_by_work ON tr_lease_winners IN , " +
		"tr_reservation_by_authorization ON tr_reservation IN  NULL_FILTERED, tr_reservation_by_expiry ON tr_reservation IN , " +
		"tr_reservation_by_idemp ON tr_reservation IN  UNIQUE NULL_FILTERED, " +
		"tr_reservation_open_by_expiry ON tr_reservation IN  NULL_FILTERED, " +
		"tr_settle_followup_by_due ON tr_settle_followup IN  NULL_FILTERED"
	if got := strings.Join(indexes, ", "); got != wantIndexes {
		t.Errorf("the indexes are %s", got)
	}
}

// leaseRow is an open lease that every check accepts.
func leaseRow(workspace, lease string, expiry time.Time) map[string]any {
	return map[string]any{
		"workspace_id": workspace, "lease_id": lease, "region": "us-central1", "workspace_shard": int64(0),
		"owner_node": "node-a", "owner_epoch": int64(1), "state": "open", "granted": int64(100),
		"allocation": int64(100), "expiry": expiry, "key_status_version": int64(0),
	}
}

// TestChecksRefuseRowsTheDesignForbids: each check refuses the row it is
// there for, naming itself, where the row without the defect is taken.
func TestChecksRefuseRowsTheDesignForbids(t *testing.T) {
	spikeStore(t)
	ctx := context.Background()
	expiry := time.Date(2026, 10, 7, 12, 0, 0, 0, time.UTC)
	insert := func(table string, row map[string]any) error {
		_, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap(table, row)})
		return err
	}
	with := func(row map[string]any, changes map[string]any) map[string]any {
		out := map[string]any{}
		for k, v := range row {
			out[k] = v
		}
		for k, v := range changes {
			out[k] = v
		}
		return out
	}
	newLease := func() (string, string) {
		workspace, lease := storetest.UniqueID("ws"), storetest.UniqueID("l")
		if err := insert("tr_lease", leaseRow(workspace, lease, expiry)); err != nil {
			t.Fatalf("a lease every check accepts is refused: %v", err)
		}
		return workspace, lease
	}
	draining := map[string]any{"state": "draining", "fence_time": expiry.Add(time.Minute), "drained_by": "owner"}
	leases := map[string]struct {
		changes map[string]any
		check   string
	}{
		"an unknown state":            {map[string]any{"state": "expired"}, "tr_lease_state"},
		"an unknown closer":           {with(draining, map[string]any{"state": "closed", "closed_at": expiry, "close_kind": "member"}), "tr_lease_kinds"},
		"a draining lease without F":  {map[string]any{"state": "draining", "drained_by": "owner"}, "tr_lease_fence"},
		"F before the expiry":         {with(draining, map[string]any{"fence_time": expiry.Add(-time.Second)}), "tr_lease_fence_after"},
		"S without T":                 {with(draining, map[string]any{"boundary_seq": int64(3)}), "tr_lease_boundary"},
		"S on an open lease":          {map[string]any{"boundary_seq": int64(3), "boundary_publish_time": expiry}, "tr_lease_boundary"},
		"closed without a time":       {with(draining, map[string]any{"state": "closed", "close_kind": "auditor"}), "tr_lease_closed"},
		"consumed beyond allocation":  {map[string]any{"consumed": int64(101)}, "tr_lease_room"},
		"an allocation not accounted": {map[string]any{"allocation": int64(101)}, "tr_lease_accounted"},
		"a negative return":           {map[string]any{"returned": int64(-5), "allocation": int64(105)}, "tr_lease_accounted"},
	}
	for name, c := range leases {
		err := insert("tr_lease", with(leaseRow(storetest.UniqueID("ws"), storetest.UniqueID("l"), expiry), c.changes))
		if err == nil || !strings.Contains(err.Error(), c.check) {
			t.Errorf("%s: want a refusal by %s, got %v", name, c.check, err)
		}
	}
	workspace, lease := newLease()
	// A lease ID is the lease's alone, across workspaces.
	if err := insert("tr_lease", leaseRow(storetest.UniqueID("ws"), lease, expiry)); err == nil ||
		!strings.Contains(err.Error(), "tr_lease_by_id") {
		t.Errorf("a second workspace's lease with the ID %s: want a refusal by tr_lease_by_id, got %v", lease, err)
	}
	key := map[string]any{"workspace_id": workspace, "lease_id": lease}
	children := []struct {
		name, table string
		row         map[string]any
		check       string
	}{
		{"a donor consumed beyond its allocation", "tr_lease_donor",
			with(key, map[string]any{"credit_shard": int64(0), "allocation": int64(10), "consumed": int64(11)}), "tr_lease_donor_room"},
		{"a snapshot without its charge", "tr_lease_hold",
			with(key, map[string]any{"authorization_id": "a1", "estimate": int64(5), "deadline": expiry, "snapshot_seq": int64(2)}), "tr_lease_hold_snapshot"},
		{"a drain row of no kind", "tr_lease_drain",
			with(key, map[string]any{"authorization_id": "a1", "record_id": "r1", "kind": "adopt", "charge": int64(1),
				"estimate": int64(5), "money": []byte("{}"), "cause": "test", "commit_ts": spanner.CommitTimestamp}), "tr_lease_drain_kind"},
	}
	for _, c := range children {
		if err := insert(c.table, c.row); err == nil || !strings.Contains(err.Error(), c.check) {
			t.Errorf("%s: want a refusal by %s, got %v", c.name, c.check, err)
		}
	}
	others := []struct {
		name, table string
		row         map[string]any
		check       string
	}{
		{"a record of no kind", "tr_lease_record", map[string]any{"authorization_id": storetest.UniqueID("a"), "kind": "usage",
			"workspace_id": workspace, "lease_id": lease, "outcome": "settled", "body": []byte("{}")}, "tr_lease_record_kind"},
		{"a record of no outcome", "tr_lease_record", map[string]any{"authorization_id": storetest.UniqueID("a"), "kind": "generation",
			"workspace_id": workspace, "lease_id": lease, "outcome": "lost", "body": []byte("{}")}, "tr_lease_record_outcome"},
		{"a member of no state", "tr_fastpath_member", map[string]any{"address": storetest.UniqueID("node"), "epoch": int64(1),
			"roles": []string{"owner"}, "state": "gone", "started_at": expiry, "heartbeat_at": expiry}, "tr_fastpath_member_state"},
	}
	for _, c := range others {
		if err := insert(c.table, c.row); err == nil || !strings.Contains(err.Error(), c.check) {
			t.Errorf("%s: want a refusal by %s, got %v", c.name, c.check, err)
		}
	}
}

// TestAnIdempotencyScopeHoldsOneReservation: production's unique index on
// a reservation's idempotency scope, as fastpath.sql copies it, refuses a
// second reservation of a scope, naming itself, and takes any number with
// none.
func TestAnIdempotencyScopeHoldsOneReservation(t *testing.T) {
	spikeStore(t)
	ctx := context.Background()
	scope := storetest.UniqueID("ws") + "#key#digest"
	reservation := func(scope any) error {
		_, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_reservation", map[string]any{
			"reservation_id": storetest.UniqueID("r"), "idempotency_scope": scope})})
		return err
	}
	if err := reservation(scope); err != nil {
		t.Fatalf("the first reservation of the scope: %v", err)
	}
	if err := reservation(scope); err == nil || !strings.Contains(err.Error(), "tr_reservation_by_idemp") {
		t.Fatalf("a second reservation of the scope: want a refusal by tr_reservation_by_idemp, got %v", err)
	}
	for range 2 {
		if err := reservation(nil); err != nil {
			t.Fatalf("a reservation of no scope: %v", err)
		}
	}
}

// TestTheEmulatorRunsTheStatementsTheStoreUses runs, once, each form of
// statement the store's later operations rest on, so that a form the
// emulator lacks shows here.
func TestTheEmulatorRunsTheStatementsTheStoreUses(t *testing.T) {
	spikeStore(t)
	ctx := context.Background()
	workspace, lease := storetest.UniqueID("ws"), storetest.UniqueID("l")
	expiry := time.Date(2026, 10, 7, 12, 0, 0, 0, time.UTC)
	_, err := shared.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_lease", leaseRow(workspace, lease, expiry)),
		spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": workspace, "shard": int64(0), "total_credits": int64(1000)}),
	})
	if err != nil {
		t.Fatal(err)
	}
	var headroom int64
	var counts []int64
	var renewed time.Time
	resp, err := shared.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		// A conditional update that returns what it wrote.
		iter := txn.Query(ctx, spanner.Statement{
			SQL: `UPDATE tr_credit_balance SET reserved = reserved + @x
			       WHERE workspace_id = @w AND shard = 0 AND total_credits - total_usage - reserved >= @x
			      THEN RETURN total_credits - total_usage - reserved`,
			Params: map[string]any{"w": workspace, "x": int64(300)},
		})
		if err := iter.Do(func(row *spanner.Row) error { return row.Column(0, &headroom) }); err != nil {
			return err
		}
		// A batch whose second statement changes no row, and an expiry
		// extended from Spanner's time, never backwards.
		var err error
		counts, err = txn.BatchUpdate(ctx, []spanner.Statement{
			{SQL: `UPDATE tr_lease SET expiry = GREATEST(expiry, TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL @ms MILLISECOND))
			        WHERE workspace_id = @w AND lease_id = @l AND state = 'open'`,
				Params: map[string]any{"w": workspace, "l": lease, "ms": int64(30000)}},
			{SQL: `UPDATE tr_lease SET revoked = TRUE WHERE workspace_id = @w AND lease_id = 'no-such-lease'`,
				Params: map[string]any{"w": workspace}},
		})
		if err != nil {
			return err
		}
		row, err := txn.ReadRow(ctx, "tr_lease", spanner.Key{workspace, lease}, []string{"expiry"})
		if err != nil {
			return err
		}
		if err := row.Column(0, &renewed); err != nil {
			return err
		}
		// Two drain rows with one commit timestamp, the second inserted
		// last, as the store writes them.
		_, err = txn.Update(ctx, spanner.Statement{
			SQL: `INSERT INTO tr_lease_drain (workspace_id, lease_id, authorization_id, record_id, kind, charge, estimate,
			        money, cause, commit_ts)
			      VALUES (@w, @l, 'a2', 'r-b', 'settle', 1, 5, b'{}', 'probe', PENDING_COMMIT_TIMESTAMP()),
			             (@w, @l, 'a1', 'r-a', 'refund', 0, 5, b'{}', 'probe', PENDING_COMMIT_TIMESTAMP())`,
			Params: map[string]any{"w": workspace, "l": lease},
		})
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("probe")})
	if err != nil {
		t.Fatal(err)
	}
	if headroom != 700 {
		t.Errorf("THEN RETURN gave headroom %d, want 700", headroom)
	}
	if len(counts) != 2 || counts[0] != 1 || counts[1] != 0 {
		t.Errorf("the batch's counts are %v, want [1 0]", counts)
	}
	if !renewed.After(resp.CommitTs.Add(25 * time.Second)) {
		t.Errorf("the expiry read back is %v, not 30 s past the commit at %v", renewed, resp.CommitTs)
	}
	// The drain rows in commit order, then record ID, through the index.
	var order []string
	iter := shared.Single().Query(ctx, spanner.Statement{
		SQL: `SELECT record_id, commit_ts FROM tr_lease_drain@{FORCE_INDEX=tr_lease_drain_by_commit}
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY commit_ts, record_id`,
		Params: map[string]any{"w": workspace, "l": lease},
	})
	err = iter.Do(func(row *spanner.Row) error {
		var id string
		var at time.Time
		if err := row.Columns(&id, &at); err != nil {
			return err
		}
		if !at.Equal(resp.CommitTs) {
			t.Errorf("row %s has commit_ts %v, not its commit's %v", id, at, resp.CommitTs)
		}
		order = append(order, id)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(order, " ") != "r-a r-b" {
		t.Errorf("the drain rows read %v", order)
	}
}

// TestGrantedAtDefaultAndMigration verifies that Store.Grant populates
// granted_at via its column default within Spanner's clock window, that
// GrantedAt returns ErrNoLease when the row is absent, and that applying the
// two granted_at schema statements to an existing table leaves pre-existing rows
// with NULL while filling rows granted afterward.
func TestGrantedAtDefaultAndMigration(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := seedWorkspace(t, 100)

	if _, _, err := s.GrantedAt(ctx, LeaseRef{Workspace: ws, LeaseID: "missing"}); !errors.Is(err, ErrNoLease) {
		t.Fatalf("GrantedAt on missing lease: got %v, want ErrNoLease", err)
	}

	before := readNow(t, shared)
	req := grantOf(ws, 40)
	got, err := s.Grant(ctx, req)
	if err != nil || got.Refused != "" {
		t.Fatalf("Grant: %+v %v", got, err)
	}
	grantedAt, ok, err := s.GrantedAt(ctx, LeaseRef{Workspace: ws, LeaseID: req.LeaseID})
	if err != nil {
		t.Fatalf("GrantedAt: %v", err)
	}
	if !ok {
		t.Fatal("granted_at is NULL on a lease granted with the column default")
	}
	if grantedAt.Before(before) || grantedAt.After(got.CommitTS) {
		t.Fatalf("granted_at %v is outside [%v, %v]", grantedAt, before, got.CommitTS)
	}

	// Build a database without the two granted_at statements, grant a lease,
	// apply the two statements, and confirm the older row keeps NULL.
	all, err := schema.Statements()
	if err != nil {
		t.Fatal(err)
	}
	var without, added []string
	for _, stmt := range all {
		if strings.Contains(stmt, "granted_at") {
			added = append(added, stmt)
		} else {
			without = append(without, stmt)
		}
	}
	if len(added) == 0 {
		t.Fatal("fastpath.sql has no granted_at statements")
	}
	dbName := storetest.UniqueID("pregrant")[:20]
	db, err := emulator.Database(ctx, dbName, without)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	oldStore, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	oldWS := storetest.UniqueID("ws")
	if _, err := db.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(oldWS),
		storetest.Member("node-a", 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": oldWS, "shard": int64(0), "total_credits": int64(200), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	preReq := grantOf(oldWS, 50)
	if res, err := oldStore.Grant(ctx, preReq); err != nil || res.Refused != "" {
		t.Fatalf("Grant before granted_at statements: %+v %v", res, err)
	}
	preRef := LeaseRef{Workspace: oldWS, LeaseID: preReq.LeaseID}
	if _, err := oldStore.Load(ctx, preRef); err != nil {
		t.Fatalf("Load before granted_at column exists: %v", err)
	}
	for _, stmt := range added {
		if err := emulator.ApplySchema(ctx, dbName, []string{stmt}); err != nil {
			t.Fatalf("ApplySchema(%q): %v", stmt, err)
		}
	}
	preGrantedAt, preOK, err := oldStore.GrantedAt(ctx, preRef)
	if err != nil {
		t.Fatalf("GrantedAt on pre-existing row: %v", err)
	}
	if preOK {
		t.Fatalf("pre-existing row gained granted_at %v, want NULL", preGrantedAt)
	}
	beforePost := readNow(t, db)
	postReq := grantOf(oldWS, 50)
	postRes, err := oldStore.Grant(ctx, postReq)
	if err != nil || postRes.Refused != "" {
		t.Fatalf("Grant after granted_at statements: %+v %v", postRes, err)
	}
	postGrantedAt, postOK, err := oldStore.GrantedAt(ctx, LeaseRef{Workspace: oldWS, LeaseID: postReq.LeaseID})
	if err != nil || !postOK {
		t.Fatalf("GrantedAt on post-migration row: %v %v %v", postGrantedAt, postOK, err)
	}
	if postGrantedAt.Before(beforePost) || postGrantedAt.After(postRes.CommitTS) {
		t.Fatalf("post-migration granted_at %v is outside [%v, %v]", postGrantedAt, beforePost, postRes.CommitTS)
	}
}

// readNow is the database's own time.
func readNow(t *testing.T, client *spanner.Client) time.Time {
	t.Helper()
	var now time.Time
	if err := client.Single().Query(context.Background(), spanner.Statement{SQL: `SELECT CURRENT_TIMESTAMP()`}).
		Do(func(r *spanner.Row) error { return r.Column(0, &now) }); err != nil {
		t.Fatal(err)
	}
	return now
}

// TestARecordIsDatedWhoeverWroteIt: a lease's record has the time it was
// written, though no writer states one, and a record from before the column has
// a time as well, since a record without one is never deleted. Written again,
// a record keeps its time.
func TestARecordIsDatedWhoeverWroteIt(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	all, err := schema.Statements()
	if err != nil {
		t.Fatal(err)
	}
	var without, added []string
	for _, stmt := range all {
		if at := strings.Fields(stmt); len(at) > 3 && strings.EqualFold(strings.Join(at[:3], " "), "ALTER TABLE tr_lease_record") {
			added = append(added, stmt)
		} else {
			without = append(without, stmt)
		}
	}
	if len(added) != 2 {
		t.Fatalf("fastpath.sql changes tr_lease_record by %q, want a column and a policy", added)
	}
	dbName := storetest.UniqueID("undated")[:20]
	db, err := emulator.Database(ctx, dbName, without)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	s, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	write := func(ids ...string) {
		t.Helper()
		var records []LeaseRecord
		for _, id := range ids {
			records = append(records, LeaseRecord{AuthorizationID: id, Kind: "generation", Outcome: "settled",
				Ref: LeaseRef{Workspace: "ws", LeaseID: "l"}, Cost: spanner.NullInt64{Int64: 1, Valid: true}, Body: []byte("{}")})
		}
		if err := s.WriteRecords(ctx, records); err != nil {
			t.Fatal(err)
		}
	}
	times := func() map[string]time.Time {
		t.Helper()
		out := map[string]time.Time{}
		if err := db.Single().Query(ctx, spanner.Statement{SQL: "SELECT authorization_id, written_at FROM tr_lease_record"}).
			Do(func(row *spanner.Row) error {
				var id string
				var at spanner.NullTime
				if err := row.Columns(&id, &at); err != nil {
					return err
				}
				if !at.Valid {
					t.Errorf("%s has no time, and would never be deleted", id)
				}
				out[id] = at.Time
				return nil
			}); err != nil {
			t.Fatal(err)
		}
		return out
	}
	write("before-1", "before-2")
	if err := emulator.ApplySchema(ctx, dbName, added); err != nil {
		t.Fatal(err)
	}
	from := readNow(t, db)
	write("after")
	first := times()
	if to := readNow(t, db); len(first) != 3 || first["after"].Before(from) || first["after"].After(to) {
		t.Errorf("the times %v, want three, and the later one's in [%v, %v]", first, from, to)
	}
	write("before-1", "after")
	if again := times(); !maps.EqualFunc(again, first, time.Time.Equal) {
		t.Errorf("written again, the times %v, want them as they were, %v", again, first)
	}
}
