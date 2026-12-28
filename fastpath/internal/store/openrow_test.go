package store

import (
	"context"
	"fmt"
	"slices"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/iterator"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The seeks of docs/design/fast-admission-terminals.md, sections 4.1 and
// 4.4, as it writes them. The emulator cannot tell that a null-filtered
// index answers a query, and says to ask Cloud Spanner; the hint, which only
// the emulator reads, turns that check off, here and nowhere else. Each is
// asked both ways below: as this SQL, and as a read of the index by key,
// which needs no hint.
const emulatorOnly = ", spanner_emulator.disable_query_null_filtered_index_check=true}"

const byLease = "tr_gateway_authorization_by_lease"

// openLeaseSeek is "an open row still names this lease".
const openLeaseSeek = "SELECT 1 FROM tr_gateway_authorization@{FORCE_INDEX=" + byLease + emulatorOnly +
	" WHERE lease_id = @lease AND settled = false LIMIT 1"

// openBeforeSeek is "an open row of this lease was admitted before T",
// answered from the index alone: it stores the row's creation time.
const openBeforeSeek = "SELECT 1 FROM tr_gateway_authorization@{FORCE_INDEX=" + byLease + emulatorOnly +
	" WHERE lease_id = @lease AND settled = false AND created_at < @t LIMIT 1"

// zeroReapSeek is the zero-reap gate's query.
const zeroReapSeek = "SELECT authorization_id FROM tr_gateway_authorization" +
	"@{FORCE_INDEX=tr_gateway_authorization_by_zero_reap" + emulatorOnly + " WHERE zero_reap_at IS NOT NULL LIMIT 1"

func anyOf(t *testing.T, it *spanner.RowIterator) bool {
	t.Helper()
	defer it.Stop()
	_, err := it.Next()
	if err == iterator.Done {
		return false
	}
	if err != nil {
		t.Fatal(err)
	}
	return true
}

// leaseEntry is one entry of the lease index, read from the index alone.
type leaseEntry struct {
	ID      string
	Created time.Time
}

// leaseEntries reads a lease's entries by key: the open ones, or the settled.
func leaseEntries(t *testing.T, lease string, settled bool) []leaseEntry {
	t.Helper()
	it := shared.Single().ReadUsingIndex(context.Background(), "tr_gateway_authorization", byLease,
		spanner.Key{lease, settled}.AsPrefix(), []string{"authorization_id", "created_at"})
	defer it.Stop()
	var out []leaseEntry
	for {
		row, err := it.Next()
		if err == iterator.Done {
			return out
		}
		if err != nil {
			t.Fatal(err)
		}
		var e leaseEntry
		if err := row.Columns(&e.ID, &e.Created); err != nil {
			t.Fatal(err)
		}
		out = append(out, e)
	}
}

// namesLease asks by SQL and by a read of the index: the two must agree, or
// the test stops.
func namesLease(t *testing.T, lease string) bool {
	t.Helper()
	bySQL := anyOf(t, shared.Single().Query(context.Background(),
		spanner.Statement{SQL: openLeaseSeek, Params: map[string]any{"lease": lease}}))
	byKey := len(leaseEntries(t, lease, false)) > 0
	if bySQL != byKey {
		t.Fatalf("an open row names %s: the query says %v, the read of the index %v", lease, bySQL, byKey)
	}
	return bySQL
}

// openBefore asks the same two ways whether an open row of the lease was
// admitted before a time.
func openBefore(t *testing.T, lease string, at time.Time) bool {
	t.Helper()
	bySQL := anyOf(t, shared.Single().Query(context.Background(),
		spanner.Statement{SQL: openBeforeSeek, Params: map[string]any{"lease": lease, "t": at}}))
	byKey := false
	for _, e := range leaseEntries(t, lease, false) {
		byKey = byKey || e.Created.Before(at)
	}
	if bySQL != byKey {
		t.Fatalf("an open row of %s before %v: the query says %v, the read of the index %v", lease, at, bySQL, byKey)
	}
	return bySQL
}

func anyZeroReap(t *testing.T) bool {
	t.Helper()
	ctx := context.Background()
	bySQL := anyOf(t, shared.Single().Query(ctx, spanner.Statement{SQL: zeroReapSeek}))
	byKey := anyOf(t, shared.Single().ReadWithOptions(ctx, "tr_gateway_authorization", spanner.AllKeys(),
		[]string{"authorization_id"}, &spanner.ReadOptions{Index: "tr_gateway_authorization_by_zero_reap", Limit: 1}))
	if bySQL != byKey {
		t.Fatalf("a zero reap: the query says %v, the read of the index %v", bySQL, byKey)
	}
	return bySQL
}

// indexedByLease is whether any entry of the lease index, under any lease,
// is this row's.
func indexedByLease(t *testing.T, id string) bool {
	t.Helper()
	it := shared.Single().ReadUsingIndex(context.Background(), "tr_gateway_authorization", byLease,
		spanner.AllKeys(), []string{"authorization_id"})
	defer it.Stop()
	for {
		row, err := it.Next()
		if err == iterator.Done {
			return false
		}
		if err != nil {
			t.Fatal(err)
		}
		var got string
		if err := row.Columns(&got); err != nil {
			t.Fatal(err)
		}
		if got == id {
			return true
		}
	}
}

func insertAuthorization(t *testing.T, id string, created time.Time, more map[string]any) {
	t.Helper()
	row := map[string]any{
		"authorization_id": id, "workspace_id": storetest.UniqueID("ws"), "key_hash": "kh",
		"model_id": "m", "provider": "p", "usage_type": "Credits", "estimated_microdollars": int64(1),
		"created_at": created,
	}
	for k, v := range more {
		row[k] = v
	}
	if _, err := shared.Apply(context.Background(),
		[]*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", row)}); err != nil {
		t.Fatal(err)
	}
}

// TestAnOpenLeasedRowIsFoundByItsLeaseUntilItSettles: a leased row's entry
// is under (its lease, not settled) from the insert that names the lease,
// and moves to (its lease, settled) in the transaction that settles the
// row, whatever that transaction names. No column is derived and no writer
// clears anything. A row with no lease has no entry, open or settled.
func TestAnOpenLeasedRowIsFoundByItsLeaseUntilItSettles(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	created := time.Date(2001, 2, 3, 4, 5, 6, 0, time.UTC)
	later := created.Add(time.Hour)
	lease, other := storetest.UniqueID("ls"), storetest.UniqueID("ls")
	first, second, unleased := storetest.UniqueID("gwa"), storetest.UniqueID("gwa"), storetest.UniqueID("gwa")
	// The row is admitted without a lease's id by today's writers.
	insertAuthorization(t, unleased, created, nil)
	insertAuthorization(t, first, created, map[string]any{"lease_id": lease})
	insertAuthorization(t, second, later, map[string]any{"lease_id": lease})

	if !namesLease(t, lease) {
		t.Fatal("the seek does not find the open rows that name the lease")
	}
	if namesLease(t, other) {
		t.Fatal("the seek finds a row for a lease none names")
	}
	if indexedByLease(t, unleased) {
		t.Fatal("a row with no lease has an entry")
	}
	open := leaseEntries(t, lease, false)
	if len(open) != 2 {
		t.Fatalf("the lease's open entries: %+v", open)
	}
	// The creation time comes from the index, which stores it.
	for _, e := range open {
		want := created
		if e.ID == second {
			want = later
		}
		if !e.Created.Equal(want) {
			t.Fatalf("%s's stored creation time: %v, want %v", e.ID, e.Created, want)
		}
	}
	// Admitted before a moment after the first; not before the first's own.
	if !openBefore(t, lease, created.Add(time.Microsecond)) {
		t.Fatal("no open row of the lease was admitted before a moment after its first")
	}
	if openBefore(t, lease, created) {
		t.Fatal("an open row of the lease was admitted before its first")
	}
	if openBefore(t, other, later.Add(time.Hour)) {
		t.Fatal("an open row of a lease none names")
	}

	// Settled by a writer that names only settled, as every settle does today.
	settle := func(id string) {
		t.Helper()
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
			[]string{"authorization_id", "settled"}, []any{id, true})}); err != nil {
			t.Fatal(err)
		}
	}
	settle(first)
	if !namesLease(t, lease) {
		t.Fatal("the lease's other open row is no longer found")
	}
	// The older row has settled: what is open was admitted later.
	if openBefore(t, lease, created.Add(time.Microsecond)) {
		t.Fatal("a settled row still counts as open and admitted before")
	}
	if !openBefore(t, lease, later.Add(time.Microsecond)) {
		t.Fatal("the open row admitted later is not found")
	}
	settle(second)
	if namesLease(t, lease) {
		t.Fatal("the seek still finds a row once every row of the lease has settled")
	}
	if openBefore(t, lease, later.Add(time.Hour)) {
		t.Fatal("a settled row still counts as open")
	}
	// The rows keep their lease's id, and their entries are the settled ones.
	if settled := leaseEntries(t, lease, true); len(settled) != 2 {
		t.Fatalf("the lease's settled entries: %+v", settled)
	}
	row, err := shared.Single().ReadRow(ctx, "tr_gateway_authorization", spanner.Key{first}, []string{"lease_id"})
	if err != nil {
		t.Fatal(err)
	}
	var kept spanner.NullString
	if err := row.Columns(&kept); err != nil {
		t.Fatal(err)
	}
	if !kept.Valid || kept.StringVal != lease {
		t.Fatalf("a settled row's lease: %v", kept)
	}
	// A settled row with no lease still has no entry.
	settle(unleased)
	if indexedByLease(t, unleased) {
		t.Fatal("a settled row with no lease has an entry")
	}
}

// TestARowGivenItsLeaseLaterIsFoundFromThen: the backfill names a lease on
// rows that were admitted without one, and a row is found by its lease from
// that write on.
func TestARowGivenItsLeaseLaterIsFoundFromThen(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	lease, id := storetest.UniqueID("ls"), storetest.UniqueID("gwa")
	insertAuthorization(t, id, time.Now().UTC(), nil)
	if namesLease(t, lease) {
		t.Fatal("a row with no lease is found by one")
	}
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "lease_id"}, []any{id, lease})}); err != nil {
		t.Fatal(err)
	}
	if !namesLease(t, lease) {
		t.Fatal("the row is not found by the lease it was given")
	}
}

// TestAZeroReapIsFoundByItsMarkAlone: the gate's query reads the index of
// rows whose refund was a zero reap's, and finds no other row. The mark is
// the refund's commit time, which Spanner writes, and it is the mark the
// index is over: a row with a generation and no mark is not found, and one
// with the mark and no generation yet (section 4.4: the refund may come
// before the settle that brings one) is.
func TestAZeroReapIsFoundByItsMarkAlone(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	if anyZeroReap(t) {
		t.Skip("another test's zero reap is in the shared database")
	}
	marked, generated := storetest.UniqueID("gwa"), storetest.UniqueID("gwa")
	// Left as it was found, for a test that asks after this one.
	defer func() {
		if _, err := shared.Apply(ctx, []*spanner.Mutation{
			spanner.Delete("tr_gateway_authorization", spanner.Key{marked}),
			spanner.Delete("tr_gateway_authorization", spanner.Key{generated})}); err != nil {
			t.Error(err)
		}
	}()
	insertAuthorization(t, marked, time.Now().UTC(), map[string]any{"settled": true})
	insertAuthorization(t, generated, time.Now().UTC(), map[string]any{"settled": true})
	if anyZeroReap(t) {
		t.Fatal("a settled row with no mark is found")
	}
	// A generation and no mark: an ordinary settle's row.
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "finalized_generation_id"}, []any{generated, "gen-" + generated})}); err != nil {
		t.Fatal(err)
	}
	if anyZeroReap(t) {
		t.Fatal("a row with a generation and no mark is found")
	}
	// The mark and no generation, written as its writers will: the commit's
	// own time, which only a column that allows it takes.
	committed, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "zero_reap_at"}, []any{marked, spanner.CommitTimestamp})})
	if err != nil {
		t.Fatal(err)
	}
	if !anyZeroReap(t) {
		t.Fatal("the marked row is not found")
	}
	entries := shared.Single().ReadUsingIndex(ctx, "tr_gateway_authorization", "tr_gateway_authorization_by_zero_reap",
		spanner.AllKeys(), []string{"authorization_id", "zero_reap_at"})
	defer entries.Stop()
	row, err := entries.Next()
	if err != nil {
		t.Fatal(err)
	}
	var id string
	var at time.Time
	if err := row.Columns(&id, &at); err != nil {
		t.Fatal(err)
	}
	if id != marked || !at.Equal(committed) {
		t.Fatalf("the index's entry: %s at %v, want %s at the commit's %v", id, at, marked, committed)
	}
	// The same by the statement its writers may use instead.
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    "UPDATE tr_gateway_authorization SET zero_reap_at = PENDING_COMMIT_TIMESTAMP() WHERE authorization_id = @id",
			Params: map[string]any{"id": generated}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

// TestAMarkedRowIsCountedOpenUntilItSettles: the open rows of a mark are
// counted by a seek on (the mark, not settled), as a roll back past the
// mark's readers asks (section 4.1). A row with no mark has no entry, and one
// that settles leaves the count in the transaction that settles it, which
// names neither the mark nor the index.
func TestAMarkedRowIsCountedOpenUntilItSettles(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	// Marks no other test writes, as long as a mark may be.
	mark, other := storetest.UniqueID("mk")[:16], "other-mark"
	open, done, unmarked, another := storetest.UniqueID("gwa"), storetest.UniqueID("gwa"), storetest.UniqueID("gwa"),
		storetest.UniqueID("gwa")
	count := func(mark string, settled bool) int64 {
		t.Helper()
		it := shared.Single().Query(ctx, spanner.Statement{SQL: "SELECT COUNT(*) FROM tr_gateway_authorization" +
			"@{FORCE_INDEX=tr_gateway_authorization_by_mark" + emulatorOnly +
			" WHERE lease_mark = @mark AND settled = @settled",
			Params: map[string]any{"mark": mark, "settled": settled}})
		defer it.Stop()
		row, err := it.Next()
		if err != nil {
			t.Fatal(err)
		}
		var n int64
		if err := row.Column(0, &n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	now := time.Now().UTC()
	insertAuthorization(t, unmarked, now, nil)
	insertAuthorization(t, open, now, map[string]any{"lease_mark": mark})
	insertAuthorization(t, done, now, map[string]any{"lease_mark": mark})
	insertAuthorization(t, another, now, map[string]any{"lease_mark": other})
	if got := count(mark, false); got != 2 {
		t.Fatalf("%d open rows of the mark, want 2", got)
	}
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    "UPDATE tr_gateway_authorization SET settled = true WHERE authorization_id = @id AND settled = false",
			Params: map[string]any{"id": done}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if opened, settled := count(mark, false), count(mark, true); opened != 1 || settled != 1 {
		t.Fatalf("after one settles, %d open and %d settled, want 1 and 1", opened, settled)
	}
	entries := shared.Single().ReadUsingIndex(ctx, "tr_gateway_authorization", "tr_gateway_authorization_by_mark",
		spanner.AllKeys(), []string{"authorization_id"})
	defer entries.Stop()
	if err := entries.Do(func(row *spanner.Row) error {
		var id string
		if err := row.Column(0, &id); err != nil {
			return err
		}
		if id == unmarked {
			t.Error("a row with no mark has an entry")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

// TestTheIndexesAreOverTheColumnsThePlanNames: each new index's key, in
// order, and what it stores, as the database has them. A seek answers the
// same for more than one index over a test's few rows; this does not.
func TestTheIndexesAreOverTheColumnsThePlanNames(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	want := map[string][]string{
		"tr_gateway_authorization_by_lease":     {"1 lease_id ASC", "2 settled ASC", "stored created_at"},
		"tr_gateway_authorization_by_zero_reap": {"1 zero_reap_at ASC"},
		"tr_gateway_authorization_by_mark":      {"1 lease_mark ASC", "2 settled ASC"},
		"tr_lease_by_retirement":                {"1 state ASC", "2 retire_at ASC"},
	}
	got := map[string][]string{}
	it := shared.Single().Query(context.Background(), spanner.Statement{SQL: `
		SELECT index_name, column_name, ordinal_position, column_ordering
		  FROM information_schema.index_columns
		 WHERE table_schema = '' AND index_name IN UNNEST(@names)
		 ORDER BY index_name, ordinal_position IS NULL, ordinal_position, column_name`,
		Params: map[string]any{"names": []string{"tr_gateway_authorization_by_lease",
			"tr_gateway_authorization_by_zero_reap", "tr_gateway_authorization_by_mark", "tr_lease_by_retirement"}}})
	defer it.Stop()
	for {
		row, err := it.Next()
		if err == iterator.Done {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		var index, column string
		var position spanner.NullInt64
		var ordering spanner.NullString
		if err := row.Columns(&index, &column, &position, &ordering); err != nil {
			t.Fatal(err)
		}
		entry := "stored " + column
		if position.Valid {
			entry = fmt.Sprintf("%d %s %s", position.Int64, column, ordering.StringVal)
		}
		got[index] = append(got[index], entry)
	}
	for index, columns := range want {
		if !slices.Equal(got[index], columns) {
			t.Errorf("%s is over %q, want %q", index, got[index], columns)
		}
	}
	if len(got) != len(want) {
		t.Errorf("the indexes read: %v", got)
	}
}

// TestALeaseIsListedByItsStateUntilItIsRetired: the retirement sweep seeks
// (closed, not retired), and the rotation runbook lists every lease not yet
// retired the same way, a state at a time. A retired lease is under neither.
func TestALeaseIsListedByItsStateUntilItIsRetired(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ws, id := storetest.UniqueID("ws"), storetest.UniqueID("ls")
	// This test's lease is told from another's by its workspace.
	listed := func(state string) bool {
		t.Helper()
		mine := func(it *spanner.RowIterator) bool {
			defer it.Stop()
			for {
				row, err := it.Next()
				if err == iterator.Done {
					return false
				}
				if err != nil {
					t.Fatal(err)
				}
				var workspace, lease string
				if err := row.Columns(&workspace, &lease); err != nil {
					t.Fatal(err)
				}
				if workspace == ws && lease == id {
					return true
				}
			}
		}
		// The state, and no retirement: the key the sweep seeks.
		byKey := mine(shared.Single().ReadUsingIndex(ctx, "tr_lease", "tr_lease_by_retirement",
			spanner.Key{state, spanner.NullTime{}}.AsPrefix(), []string{"workspace_id", "lease_id"}))
		bySQL := mine(shared.Single().Query(ctx, spanner.Statement{
			SQL: "SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=tr_lease_by_retirement}" +
				" WHERE state = @state AND retire_at IS NULL",
			Params: map[string]any{"state": state}}))
		if byKey != bySQL {
			t.Fatalf("listed as %s and not retired: the read of the index says %v, the query %v", state, byKey, bySQL)
		}
		return byKey
	}
	only := func(want string) {
		t.Helper()
		for _, state := range []string{"open", "draining", "closed"} {
			if got := listed(state); got != (state == want) {
				t.Fatalf("listed as %s: %v, with the lease %q", state, got, want)
			}
		}
	}
	now := time.Now().UTC()
	open := map[string]any{
		"workspace_id": ws, "lease_id": id, "region": "r", "workspace_shard": int64(0), "owner_node": "n",
		"owner_epoch": int64(1), "state": "open", "granted": int64(10), "allocation": int64(10),
		"expiry": now.Add(time.Minute), "key_status_version": int64(0),
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease", open)}); err != nil {
		t.Fatal(err)
	}
	only("open")
	update := func(columns []string, values []any) {
		t.Helper()
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
			append([]string{"workspace_id", "lease_id"}, columns...), append([]any{ws, id}, values...))}); err != nil {
			t.Fatal(err)
		}
	}
	update([]string{"state", "fence_time", "drained_by"}, []any{"draining", now.Add(time.Minute), "auditor"})
	only("draining")
	update([]string{"state", "closed_at", "close_kind"}, []any{"closed", now, "auditor"})
	only("closed")
	update([]string{"retire_at"}, []any{now})
	only("")
}

// unretired lists the workspace's leases that are not retired, a state at
// a time, as the census does, by the reads it is given.
func unretired(t *testing.T, ws string, read func(state string) *spanner.RowIterator, between func(state string)) []string {
	t.Helper()
	var out []string
	for _, state := range []string{"closed", "draining", "open"} {
		it := read(state)
		for {
			row, err := it.Next()
			if err == iterator.Done {
				break
			}
			if err != nil {
				t.Fatal(err)
			}
			var workspace, lease string
			if err := row.Columns(&workspace, &lease); err != nil {
				t.Fatal(err)
			}
			if workspace == ws {
				out = append(out, lease+" "+state)
			}
		}
		it.Stop()
		between(state)
	}
	return out
}

// TestTheCensusListsTheLeasesAtOneTime: the leases not yet retired are
// listed a state at a time, and a lease that changes state between two of
// those reads is in neither when each read takes its own time. So the
// census reads every state in one read-only transaction, at one time
// (section 4.1): the lease is listed as it was then.
func TestTheCensusListsTheLeasesAtOneTime(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	columns := []string{"workspace_id", "lease_id"}
	for _, oneTime := range []bool{false, true} {
		ws, id := storetest.UniqueID("ws"), storetest.UniqueID("ls")
		now := time.Now().UTC()
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease", map[string]any{
			"workspace_id": ws, "lease_id": id, "region": "r", "workspace_shard": int64(0), "owner_node": "n",
			"owner_epoch": int64(1), "state": "draining", "granted": int64(10), "allocation": int64(10),
			"expiry": now.Add(time.Minute), "key_status_version": int64(0),
			"fence_time": now.Add(time.Minute), "drained_by": "auditor"})}); err != nil {
			t.Fatal(err)
		}
		// The lease closes, kept by an open row, after the closed leases are
		// read and before the draining ones.
		closes := func(state string) {
			if state != "closed" {
				return
			}
			if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
				[]string{"workspace_id", "lease_id", "state", "closed_at", "close_kind"},
				[]any{ws, id, "closed", now, "auditor"})}); err != nil {
				t.Fatal(err)
			}
		}
		key := func(state string) spanner.KeySet { return spanner.Key{state, spanner.NullTime{}}.AsPrefix() }
		var got []string
		if oneTime {
			txn := shared.ReadOnlyTransaction()
			got = unretired(t, ws, func(state string) *spanner.RowIterator {
				return txn.ReadUsingIndex(ctx, "tr_lease", "tr_lease_by_retirement", key(state), columns)
			}, closes)
			txn.Close()
		} else {
			got = unretired(t, ws, func(state string) *spanner.RowIterator {
				return shared.Single().ReadUsingIndex(ctx, "tr_lease", "tr_lease_by_retirement", key(state), columns)
			}, closes)
		}
		want := []string{}
		if oneTime {
			want = []string{id + " draining"}
		}
		if !slices.Equal(got, want) {
			t.Fatalf("read at one time (%v), the lease is listed as %q, want %q", oneTime, got, want)
		}
	}
}

// TestALeasesFloorIsReadWithItsRetirement: the floor is a cell of the
// lease's own row, beside the retirement a leased insert already reads, so
// the insert's one read has both; no lease has one until a census sets it.
func TestALeasesFloorIsReadWithItsRetirement(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	ws, id := storetest.UniqueID("ws"), storetest.UniqueID("ls")
	now := time.Now().UTC()
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease", map[string]any{
		"workspace_id": ws, "lease_id": id, "region": "r", "workspace_shard": int64(0), "owner_node": "n",
		"owner_epoch": int64(1), "state": "open", "granted": int64(10), "allocation": int64(10),
		"expiry": now.Add(time.Minute), "key_status_version": int64(0)})}); err != nil {
		t.Fatal(err)
	}
	read := func() (retire, floor spanner.NullTime) {
		t.Helper()
		row, err := shared.Single().ReadRow(ctx, "tr_lease", spanner.Key{ws, id}, []string{"retire_at", "admit_floor"})
		if err != nil {
			t.Fatal(err)
		}
		if err := row.Columns(&retire, &floor); err != nil {
			t.Fatal(err)
		}
		return retire, floor
	}
	if retire, floor := read(); retire.Valid || floor.Valid {
		t.Fatalf("a new lease's retirement and floor: %v, %v", retire, floor)
	}
	cutoff := now.Add(-time.Hour).Truncate(time.Microsecond)
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
		[]string{"workspace_id", "lease_id", "admit_floor"}, []any{ws, id, cutoff})}); err != nil {
		t.Fatal(err)
	}
	if retire, floor := read(); retire.Valid || !floor.Valid || !floor.Time.Equal(cutoff) {
		t.Fatalf("the lease's retirement and floor once a census set it: %v, %v", retire, floor)
	}
}
