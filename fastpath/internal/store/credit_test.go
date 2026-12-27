package store

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// seedWorkspace writes a workspace's credit rows, one per amount of credit,
// at tier 3, unmarked, nothing used or reserved, and returns its ID.
func seedWorkspace(t *testing.T, credits ...int64) string {
	t.Helper()
	workspace := storetest.UniqueID("ws")
	// Enabled for the fast path, and the tests' owner a member serving, so
	// its grants are taken (workspace.go, grant.go).
	mutations := []*spanner.Mutation{storetest.Enabled(workspace), storetest.Member("node-a", 1)}
	for shard, c := range credits {
		mutations = append(mutations, spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": workspace, "shard": int64(shard), "total_credits": c, "trust_tier": int64(3)}))
	}
	if _, err := shared.Apply(context.Background(), mutations); err != nil {
		t.Fatal(err)
	}
	return workspace
}

// setRows sets columns on every credit row of a workspace, and setRow on
// one. Both write with DML: on the emulator, an update mutation resets the
// columns it does not name to their defaults (store.go).
func setRows(t *testing.T, workspace string, values map[string]any) {
	t.Helper()
	setWhere(t, workspace, -1, values)
}

func setRow(t *testing.T, workspace string, shard int64, values map[string]any) {
	t.Helper()
	setWhere(t, workspace, shard, values)
}

func setWhere(t *testing.T, workspace string, shard int64, values map[string]any) {
	t.Helper()
	params := map[string]any{"w": workspace, "shard": shard}
	var set []string
	for column, v := range values {
		set = append(set, column+" = @"+column)
		params[column] = v
	}
	_, err := shared.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: "UPDATE tr_credit_balance SET " + strings.Join(set, ", ") +
				" WHERE workspace_id = @w AND (@shard < 0 OR shard = @shard)",
			Params: params,
		})
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

// row is a credit row as a test reads it.
type row struct {
	credits, usage, reserved int64
	marked                   bool
}

func (r row) headroom() int64 { return r.credits - r.usage - r.reserved }

func readRows(t *testing.T, workspace string) []row {
	t.Helper()
	var rows []row
	err := single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT total_credits, total_usage, reserved, COALESCE(in_debt, FALSE) FROM tr_credit_balance
		       WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": workspace},
	}).Do(func(r *spanner.Row) error {
		var x row
		if err := r.Columns(&x.credits, &x.usage, &x.reserved, &x.marked); err != nil {
			return err
		}
		rows = append(rows, x)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return rows
}

// creditShards says how the workspace's credit rows differ from the shards
// seeded, 0 to n-1, if they do: a row dropped, added or renumbered is seen
// before any value is compared, since readRows returns only what is there.
func creditShards(workspace string, n int) error {
	var got []int64
	err := single().Query(context.Background(), spanner.Statement{
		SQL:    `SELECT shard FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": workspace},
	}).Do(func(r *spanner.Row) error {
		var shard int64
		if err := r.Column(0, &shard); err != nil {
			return err
		}
		got = append(got, shard)
		return nil
	})
	if err != nil {
		return err
	}
	want := make([]int64, n)
	for i := range want {
		want[i] = int64(i)
	}
	if !slices.Equal(got, want) {
		return fmt.Errorf("the credit rows are shards %v, and %v were seeded", got, want)
	}
	return nil
}

// Metadata the store neither reads nor writes, seeded on every credit row
// of a walk's workspace so a write that reset a column to its default, or
// copied one into another, is seen: the tier it reads, a computed time, an
// epoch, and a reconciled-through time an hour on. By DML: an update
// mutation on the emulator resets the row's other defaulted columns. The
// instant is this file's own: the walks' files are left out of the race
// build, and these helpers are in it.
const seededEpoch = 17

var seededAt = time.Date(2026, 10, 8, 1, 0, 0, 0, time.UTC)

func seedCreditMetadata(t testing.TB, workspace string) {
	t.Helper()
	_, err := shared.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_credit_balance SET trust_computed_at = @t, pause_epoch = @e, trust_reconciled_through = @u
			       WHERE workspace_id = @w`,
			Params: map[string]any{"t": seededAt, "u": seededAt.Add(time.Hour), "e": int64(seededEpoch), "w": workspace},
		})
		return err
	})
	if err != nil {
		t.Fatalf("seeding the credit rows' metadata: %v", err)
	}
}

// creditMetadata says how a credit row's columns other than its money and
// mark differ from what seedWorkspace and seedCreditMetadata left, if they
// do: the tier, the seeded times and epoch, and nothing else set.
func creditMetadata(workspace string) error {
	type meta struct {
		shard    int64
		tier     spanner.NullInt64
		computed spanner.NullTime
		latched  spanner.NullTime
		override spanner.NullInt64
		causes   []spanner.NullString
		epoch    spanner.NullInt64
		through  spanner.NullTime
		source   spanner.NullTime
	}
	var problem error
	err := single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT shard, trust_tier, trust_computed_at, trust_latched_at, trust_override_tier, billing_pause_causes,
		             pause_epoch, trust_reconciled_through, source_updated_at
		        FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": workspace},
	}).Do(func(r *spanner.Row) error {
		var m meta
		if err := r.Columns(&m.shard, &m.tier, &m.computed, &m.latched, &m.override, &m.causes, &m.epoch, &m.through,
			&m.source); err != nil {
			return err
		}
		if m.tier != (spanner.NullInt64{Int64: 3, Valid: true}) || !m.computed.Valid || !m.computed.Time.Equal(seededAt) ||
			m.latched.Valid || m.override.Valid || len(m.causes) != 0 ||
			m.epoch != (spanner.NullInt64{Int64: seededEpoch, Valid: true}) ||
			!m.through.Valid || !m.through.Time.Equal(seededAt.Add(time.Hour)) || m.source.Valid {
			problem = fmt.Errorf("shard %d's other columns are %+v, and the walk seeded tier 3, epoch %d, computed at %v and reconciled an hour on",
				m.shard, m, seededEpoch, seededAt)
		}
		return nil
	})
	if err != nil {
		return err
	}
	return problem
}

// creditRowsText is every column of the workspace's credit rows, in shard
// order, as text: held equal across a write that must leave them alone.
func creditRowsText(workspace string) (string, error) {
	var b strings.Builder
	err := single().Query(context.Background(), spanner.Statement{
		SQL:    `SELECT * FROM tr_credit_balance WHERE workspace_id = @w ORDER BY shard`,
		Params: map[string]any{"w": workspace},
	}).Do(func(r *spanner.Row) error {
		for i, name := range r.ColumnNames() {
			var v spanner.GenericColumnValue
			if err := r.Column(i, &v); err != nil {
				return err
			}
			fmt.Fprintf(&b, "%s=%v ", name, v.Value.AsInterface())
		}
		b.WriteString("; ")
		return nil
	})
	return b.String(), err
}

// lastLanded is the commit timestamp of the last write a running walk made,
// zero outside a walk. A walk's writes are serialized, each stamped through
// stamps.next, so a read at or after the last commit sees every write the
// walk made; and on the emulator a strong read costs about 110 ms where a
// read bounded below by that timestamp costs about 12 (measured 2026-10-12),
// the difference between a two-hour debt walk and a short one. A bound that
// missed a write would fail a check against the ledger, never pass one.
var lastLanded time.Time

// single is a single-use read-only transaction for the test helpers'
// reads: at or after the running walk's last commit, or strong.
func single() *spanner.ReadOnlyTransaction {
	ro := shared.Single()
	if !lastLanded.IsZero() {
		ro = ro.WithTimestampBound(spanner.MinReadTimestamp(lastLanded))
	}
	return ro
}

func headrooms(rows []row) []int64 {
	out := make([]int64, len(rows))
	for i, r := range rows {
		out[i] = r.headroom()
	}
	return out
}

func marks(rows []row) []bool {
	out := make([]bool, len(rows))
	for i, r := range rows {
		out[i] = r.marked
	}
	return out
}

// inTransaction runs f in a read-write transaction of the shared database.
func inTransaction(t *testing.T, f func(context.Context, *spanner.ReadWriteTransaction) error) error {
	t.Helper()
	_, err := shared.ReadWriteTransaction(context.Background(), f)
	return err
}

func TestARaiseThatLeavesARowNegativeIsCovered(t *testing.T) {
	spikeStore(t)
	ws := seedWorkspace(t, 10, 50, 50)
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		headroom, err := adjust(ctx, txn, ws, 0, 40, 0, "test")
		if err == nil && headroom != -30 {
			t.Errorf("the raise returned headroom %d, want -30", headroom)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	rows := readRows(t, ws)
	if got := headrooms(rows); !slices.Equal(got, []int64{0, 20, 50}) || slices.Contains(marks(rows), true) {
		t.Fatalf("after the raise: headroom %v, marks %v; want [0 20 50] unmarked, covered from shard 1", got, marks(rows))
	}
	if rows[0].reserved != 40 || rows[0].credits != 40 || rows[1].credits != 20 {
		t.Fatalf("the raise moved %+v", rows)
	}
}

func TestARaiseThatLeavesTheSumNegativeMarksEveryRow(t *testing.T) {
	spikeStore(t)
	ws := seedWorkspace(t, 10, 10)
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := adjust(ctx, txn, ws, 0, 30, 0, "test")
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	rows := readRows(t, ws)
	if got := headrooms(rows); !slices.Equal(got, []int64{-20, 10}) || !slices.Equal(marks(rows), []bool{true, true}) {
		t.Fatalf("after the raise: headroom %v, marks %v; want [-20 10], every row marked, nothing moved", got, marks(rows))
	}
}

func TestAMatchedBookingKeepsTheHeadroom(t *testing.T) {
	spikeStore(t)
	ws := seedWorkspace(t, 100)
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		if ok, err := reserve(ctx, txn, ws, 0, 40, "test"); err != nil || !ok {
			t.Fatalf("reserve: %v %v", ok, err)
		}
		_, err := adjust(ctx, txn, ws, 0, -25, 25, "test")
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	if rows := readRows(t, ws); rows[0] != (row{credits: 100, usage: 25, reserved: 15}) {
		t.Fatalf("after booking 25 of 40 reserved: %+v", rows[0])
	}
}

func TestAFaultBookedAsUsageIsCovered(t *testing.T) {
	spikeStore(t)
	ws := seedWorkspace(t, 10, 100)
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		if ok, err := reserve(ctx, txn, ws, 0, 10, "test"); err != nil || !ok {
			t.Fatalf("reserve: %v %v", ok, err)
		}
		// A charge of 15 against an allocation of 10: 10 matched, 5 a fault.
		_, err := adjust(ctx, txn, ws, 0, -10, 15, "test")
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	rows := readRows(t, ws)
	if got := headrooms(rows); !slices.Equal(got, []int64{0, 95}) || slices.Contains(marks(rows), true) {
		t.Fatalf("after the fault: headroom %v, marks %v; want [0 95] unmarked", got, marks(rows))
	}
}

func TestAReleaseOnAMarkedWorkspaceRepaysDebtFirst(t *testing.T) {
	spikeStore(t)
	// Shard 0 owes 30; shard 1 reserves 20 it does not have: signed -50.
	ws := seedWorkspace(t, 0, 0)
	setRows(t, ws, map[string]any{"in_debt": true})
	setRow(t, ws, 0, map[string]any{"total_usage": int64(30)})
	setRow(t, ws, 1, map[string]any{"reserved": int64(20)})
	release20 := func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		return release(ctx, txn, ws, 1, 20, "test")
	}
	if err := inTransaction(t, release20); err != nil {
		t.Fatal(err)
	}
	rows := readRows(t, ws)
	// The 20 freed on shard 1 repays shard 0 first; the sum is still -30.
	if got := headrooms(rows); !slices.Equal(got, []int64{-10, -20}) || !slices.Equal(marks(rows), []bool{true, true}) {
		t.Fatalf("after the release: headroom %v, marks %v; want [-10 -20], marked", got, marks(rows))
	}

	// Shard 0 owes 20; shard 1 holds 10 and reserves 40: signed -10.
	ws = seedWorkspace(t, 0, 50)
	setRows(t, ws, map[string]any{"in_debt": true})
	setRow(t, ws, 0, map[string]any{"total_usage": int64(20)})
	setRow(t, ws, 1, map[string]any{"reserved": int64(40)})
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		return release(ctx, txn, ws, 1, 40, "test")
	})
	if err != nil {
		t.Fatal(err)
	}
	rows = readRows(t, ws)
	// 20 of the 40 repays shard 0, the mark clears, and 20 stays on shard 1.
	if got := headrooms(rows); !slices.Equal(got, []int64{0, 30}) || slices.Contains(marks(rows), true) {
		t.Fatalf("after the release: headroom %v, marks %v; want [0 30], unmarked", got, marks(rows))
	}
}

func TestCreditRowsMustBeShardsZeroToN(t *testing.T) {
	spikeStore(t)
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{
		spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": int64(10)}),
		spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": ws, "shard": int64(2), "total_credits": int64(10)}),
	}); err != nil {
		t.Fatal(err)
	}
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := squareCreditRows(ctx, txn, ws, "test")
		return err
	})
	if !errors.Is(err, ErrCreditRowsIncomplete) {
		t.Fatalf("rows 0 and 2: %v", err)
	}
}

func TestAWriteToARowThatChangedStopsTheTransaction(t *testing.T) {
	spikeStore(t)
	ws := seedWorkspace(t, 10, 10)
	err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		stale := creditRows{headroom: []int64{11, 10}, marks: []bool{false, false}}
		return writeCreditRows(ctx, txn, ws, stale, []int64{0, 21}, false, "test")
	})
	if !errors.Is(err, ErrCreditRowsChanged) {
		t.Fatalf("a write from a stale read: %v", err)
	}
	if got := headrooms(readRows(t, ws)); !slices.Equal(got, []int64{10, 10}) {
		t.Fatalf("the stopped transaction wrote %v", got)
	}
}

// TestInDebtIsTheGrantsReading: a mark on any row, the first or not, is the
// workspace's, as it is a grant's refusal, and a NULL is none.
func TestInDebtIsTheGrantsReading(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	marked := seedWorkspace(t, 100)
	setRows(t, marked, map[string]any{"in_debt": true})
	unmarked := seedWorkspace(t, 100)
	nullMark := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": nullMark, "shard": int64(0), "total_credits": int64(100), "in_debt": spanner.NullBool{},
		}),
	}); err != nil {
		t.Fatal(err)
	}
	rawRow, err := shared.Single().ReadRow(ctx, "tr_credit_balance", spanner.Key{nullMark, int64(0)}, []string{"in_debt"})
	if err != nil {
		t.Fatal(err)
	}
	var rawNull spanner.NullBool
	if err := rawRow.Column(0, &rawNull); err != nil || rawNull.Valid {
		t.Fatalf("nullMark row in_debt = %+v, %v; want NULL", rawNull, err)
	}
	twoShard := seedWorkspace(t, 10, 10)
	if err := inTransaction(t, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := adjust(ctx, txn, twoShard, 0, 30, 0, "test")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	missing := storetest.UniqueID("ws")
	// A repair that wrote its first row alone leaves the mark on another.
	secondOnly, firstOnly := seedWorkspace(t, 10, 10, 10), seedWorkspace(t, 10, 10, 10)
	for ws, shard := range map[string]int64{secondOnly: 1, firstOnly: 0} {
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": shard, "in_debt": true})}); err != nil {
			t.Fatal(err)
		}
		if refused, err := s.GrantReadiness(ctx, ws); err != nil || refused != RefusedInDebt {
			t.Fatalf("the grant's reading: %q %v", refused, err)
		}
		if got, err := s.InDebt(ctx, []string{ws}); err != nil || !got[ws] {
			t.Fatalf("a mark on row %d alone: %v %v, want marked", shard, got, err)
		}
	}

	got, err := s.InDebt(ctx, []string{marked, unmarked, nullMark, twoShard, missing, marked})
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 4 {
		t.Fatalf("InDebt returned %v, want 4 entries", got)
	}
	if v, ok := got[marked]; !ok || !v {
		t.Errorf("marked workspace: got (%v, %v), want (true, true)", v, ok)
	}
	if v, ok := got[unmarked]; !ok || v {
		t.Errorf("unmarked workspace: got (%v, %v), want (false, true)", v, ok)
	}
	if v, ok := got[nullMark]; !ok || v {
		t.Errorf("NULL in_debt workspace: got (%v, %v), want (false, true)", v, ok)
	}
	if v, ok := got[twoShard]; !ok || !v {
		t.Errorf("two-shard marked workspace: got (%v, %v), want (true, true)", v, ok)
	}
	if v, ok := got[missing]; ok {
		t.Errorf("workspace without rows: got (%v, true), want absent", v)
	}

	// Strong read sees a mark change committed right before it.
	setRows(t, marked, map[string]any{"in_debt": false})
	setRows(t, unmarked, map[string]any{"in_debt": true})
	got, err = s.InDebt(ctx, []string{marked, unmarked})
	if err != nil {
		t.Fatal(err)
	}
	if got[marked] || !got[unmarked] {
		t.Fatalf("after flipping marks: %v, want %s false and %s true", got, marked, unmarked)
	}
}

func TestInDebtUsesOneStrongTaggedPrimaryKeyRead(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	marked := seedWorkspace(t, 100)
	setRows(t, marked, map[string]any{"in_debt": true})
	unmarked := seedWorkspace(t, 100)
	twoShard := seedWorkspace(t, 10, 10)
	setRows(t, twoShard, map[string]any{"in_debt": true})

	var mu sync.Mutex
	var reads []*spannerpb.ReadRequest
	var sqlCount, beginCount, commitCount int
	record := func(m any) {
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.ReadRequest:
			reads = append(reads, r)
		case *spannerpb.ExecuteSqlRequest:
			sqlCount++
		case *spannerpb.BeginTransactionRequest:
			beginCount++
		case *spannerpb.CommitRequest:
			commitCount++
		}
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
		opts ...grpc.CallOption) error {
		record(req)
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	stream := storetest.FaultStreamInterceptor(func(_ context.Context, _ string, msg any) error {
		record(msg)
		return nil
	})
	client, err := emulator.Client(ctx, "spike",
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(stream)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}

	// Empty lists make no Spanner call.
	for _, empty := range [][]string{nil, {}} {
		got, err := s.InDebt(ctx, empty)
		if err != nil || len(got) != 0 {
			t.Fatalf("InDebt(%v) = %v, %v; want empty map, nil", empty, got, err)
		}
	}
	mu.Lock()
	if len(reads) != 0 || sqlCount != 0 || beginCount != 0 || commitCount != 0 {
		t.Fatalf("empty InDebt made calls: reads=%d sql=%d begin=%d commit=%d",
			len(reads), sqlCount, beginCount, commitCount)
	}
	mu.Unlock()

	got, err := s.InDebt(ctx, []string{marked, twoShard, unmarked, marked})
	if err != nil {
		t.Fatal(err)
	}
	if !got[marked] || !got[twoShard] || got[unmarked] || len(got) != 3 {
		t.Fatalf("InDebt = %v", got)
	}

	mu.Lock()
	defer mu.Unlock()
	if sqlCount != 0 || beginCount != 0 || commitCount != 0 {
		t.Fatalf("saw sql=%d begin=%d commit=%d, want all 0", sqlCount, beginCount, commitCount)
	}
	if len(reads) != 1 {
		t.Fatalf("saw %d ReadRequest calls, want 1", len(reads))
	}
	req := reads[0]
	if req.GetTable() != "tr_credit_balance" || req.GetIndex() != "" {
		t.Fatalf("table=%q index=%q, want tr_credit_balance primary key", req.GetTable(), req.GetIndex())
	}
	if tag := req.GetRequestOptions().GetRequestTag(); tag != "fastpath-in-debt" {
		t.Fatalf("RequestTag = %q, want fastpath-in-debt", tag)
	}
	// Matches EnabledWorkspaces, which leaves priority unspecified (Spanner default).
	if prio := req.GetRequestOptions().GetPriority(); prio != spannerpb.RequestOptions_PRIORITY_UNSPECIFIED {
		t.Fatalf("Priority = %v, want PRIORITY_UNSPECIFIED", prio)
	}
	if !req.GetTransaction().GetSingleUse().GetReadOnly().GetStrong() {
		t.Fatalf("transaction = %v, want single-use strong read", req.GetTransaction())
	}
	if !slices.Equal(req.GetColumns(), []string{"workspace_id", "in_debt"}) {
		t.Fatalf("columns = %v, want [workspace_id in_debt]", req.GetColumns())
	}
	// Each workspace's rows once, by the primary key's first part.
	ks := req.GetKeySet()
	if ks.GetAll() || len(ks.GetKeys()) != 0 {
		t.Fatalf("key set = %v, want a range for each workspace", ks)
	}
	var gotKeys []string
	for _, r := range ks.GetRanges() {
		first, last := r.GetStartClosed().GetValues(), r.GetEndClosed().GetValues()
		if len(first) != 1 || len(last) != 1 || first[0].GetStringValue() != last[0].GetStringValue() {
			t.Fatalf("range = %v, want one workspace's rows", r)
		}
		gotKeys = append(gotKeys, first[0].GetStringValue())
	}
	slices.Sort(gotKeys)
	wantKeys := []string{marked, twoShard, unmarked}
	slices.Sort(wantKeys)
	if !slices.Equal(gotKeys, wantKeys) {
		t.Fatalf("key workspaces = %v, want %v", gotKeys, wantKeys)
	}
}

func assertNonLocalSentinel(t *testing.T, name string, err, sentinel error) {
	t.Helper()
	if !errors.Is(err, sentinel) {
		t.Fatalf("%s: got %v, want %v", name, err, sentinel)
	}
	var local LocalError
	if errors.As(err, &local) {
		t.Fatalf("%s: %v unexpectedly wrapped in LocalError", name, err)
	}
}

func contiguousShards(n int) []int64 {
	out := make([]int64, n)
	for i := range out {
		out[i] = int64(i)
	}
	return out
}

func TestShardCountInvariantFakeSpanner(t *testing.T) {
	ctx := context.Background()
	fake, client := storetest.StartFakeSpanner(t)
	db := newFakeCommitDB(fake)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	db.members["node-a"] = 1

	t.Run("readCreditRows", func(t *testing.T) {
		cases := []struct {
			name   string
			shards []int64
			want   error
		}{
			{"0..63 accepted", contiguousShards(MaxCreditShards), nil},
			{"0..64 rejected", contiguousShards(MaxCreditShards + 1), errTooManyCreditShards},
			{"negative shard", []int64{-1}, ErrCreditRowsIncomplete},
			{"sparse 0 and 64", []int64{0, MaxCreditShards}, ErrCreditRowsIncomplete},
			{"empty", nil, ErrCreditRowsIncomplete},
		}
		for _, c := range cases {
			ws := "ws-credit-" + c.name
			db.enabled[ws] = true
			db.setCreditShards(ws, c.shards, 100)

			ro := client.Single()
			rows, err := readCreditRows(ctx, ro, ws, "test")
			ro.Close()
			if c.want == nil {
				if err != nil || len(rows.headroom) != MaxCreditShards {
					t.Fatalf("%s: readCreditRows got len=%d err=%v", c.name, len(rows.headroom), err)
				}
				if refused, err := s.GrantReadiness(ctx, ws); err != nil || refused != "" {
					t.Fatalf("%s: GrantReadiness got refused=%q err=%v", c.name, refused, err)
				}
			} else {
				assertNonLocalSentinel(t, c.name+" direct", err, c.want)
				_, gerr := s.Grant(ctx, grantOf(ws, 10))
				assertNonLocalSentinel(t, c.name+" via Grant", gerr, c.want)
			}
		}
	})

	t.Run("readLeaseMoney", func(t *testing.T) {
		cases := []struct {
			name   string
			shards []int64
			reject bool
		}{
			{"0..63 accepted", contiguousShards(MaxCreditShards), false},
			{"0..64 rejected", contiguousShards(MaxCreditShards + 1), true},
			{"negative shard", []int64{-1}, true},
			{"sparse 0 and 64", []int64{0, MaxCreditShards}, true},
			{"sparse 64 only", []int64{MaxCreditShards}, true},
		}
		for _, c := range cases {
			ref := LeaseRef{Workspace: "ws-lm-" + c.name, LeaseID: "l-lm-" + c.name}
			db.setCreditShards(ref.Workspace, contiguousShards(MaxCreditShards), 1000)
			db.addLease(ref, "open", c.shards, 10, 0)

			// Book-only Commit exercises readLeaseMoney without reading tr_credit_balance.
			res, _, err := s.Commit(ctx, []CommitRequest{{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(1, 0)}}})
			if !c.reject {
				if err != nil || len(res) != 1 || res[0].Refused != "" {
					t.Fatalf("%s: Commit got %+v %v", c.name, res, err)
				}
				closeRes, cerr := s.CloseLease(ctx, ref, 1, time.Time{}, time.Now().UTC())
				if cerr != nil || closeRes.Refused != RefusedNotDraining {
					t.Fatalf("%s: CloseLease got %+v %v", c.name, closeRes, cerr)
				}
			} else {
				assertLocalSentinel(t, c.name+" Commit", err, errTooManyCreditShards)
				_, cerr := s.CloseLease(ctx, ref, 0, time.Time{}, time.Now().UTC())
				assertLocalSentinel(t, c.name+" CloseLease", cerr, errTooManyCreditShards)
			}
		}
	})

	t.Run("readGranted", func(t *testing.T) {
		cases := []struct {
			name   string
			shards []int64
			reject bool
		}{
			{"0..63 accepted", contiguousShards(MaxCreditShards), false},
			{"0..64 rejected", contiguousShards(MaxCreditShards + 1), true},
			{"negative shard", []int64{-1}, true},
			{"sparse 0 and 64", []int64{0, MaxCreditShards}, true},
			{"sparse 64 only", []int64{MaxCreditShards}, true},
		}
		for _, c := range cases {
			ref := LeaseRef{Workspace: "ws-rg-" + c.name, LeaseID: "l-rg-" + c.name}
			db.addLease(ref, "open", c.shards, 10, 0)
			req := GrantRequest{
				Workspace: ref.Workspace,
				LeaseID:   ref.LeaseID,
				Region:    "us-central1",
				Owner:     Owner{Node: "node-a", Epoch: 1},
				Amount:    int64(len(c.shards)) * 10,
			}
			got, err := s.Grant(ctx, req)
			if !c.reject {
				if err != nil || got.Refused != "" || len(got.Donors) != MaxCreditShards {
					t.Fatalf("%s: Grant retry got donors=%d refused=%q err=%v", c.name, len(got.Donors), got.Refused, err)
				}
			} else {
				assertNonLocalSentinel(t, c.name+" Grant retry", err, errTooManyCreditShards)
			}
		}
	})
}

func TestShardCountInvariantEmulator(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	expiry := time.Now().UTC().Add(time.Hour)

	applyShards := func(ws string, shards []int64) {
		t.Helper()
		dropWorkspace(t, ws)
		muts := []*spanner.Mutation{storetest.Enabled(ws), storetest.Member(owner.Node, owner.Epoch)}
		for _, sh := range shards {
			muts = append(muts, spanner.InsertMap("tr_credit_balance", map[string]any{
				"workspace_id": ws, "shard": sh, "total_credits": int64(100), "trust_tier": int64(3),
			}))
		}
		if _, err := shared.Apply(ctx, muts); err != nil {
			t.Fatal(err)
		}
	}
	seedLeaseWithDonors := func(ws, leaseID string, shards []int64) int64 {
		t.Helper()
		total := int64(len(shards)) * 10
		lr := leaseRow(ws, leaseID, expiry)
		lr["granted"], lr["allocation"] = total, total
		muts := []*spanner.Mutation{spanner.InsertMap("tr_lease", lr)}
		for _, sh := range shards {
			muts = append(muts, spanner.InsertMap("tr_lease_donor", map[string]any{
				"workspace_id": ws, "lease_id": leaseID, "credit_shard": sh, "allocation": int64(10),
			}))
		}
		if _, err := shared.Apply(ctx, muts); err != nil {
			t.Fatal(err)
		}
		return total
	}

	// readCreditRows: 0..63 ok, 0..64 bare errTooManyCreditShards, -1 and [0,64] ErrCreditRowsIncomplete.
	for _, c := range []struct {
		name   string
		shards []int64
		want   error
	}{
		{"0..63", contiguousShards(MaxCreditShards), nil},
		{"0..64", contiguousShards(MaxCreditShards + 1), errTooManyCreditShards},
		{"-1", []int64{-1}, ErrCreditRowsIncomplete},
		{"0,64", []int64{0, MaxCreditShards}, ErrCreditRowsIncomplete},
	} {
		ws := storetest.UniqueID("ws")
		applyShards(ws, c.shards)
		ro := shared.Single()
		rows, err := readCreditRows(ctx, ro, ws, "test")
		ro.Close()
		if c.want == nil {
			if err != nil || len(rows.headroom) != MaxCreditShards {
				t.Fatalf("readCreditRows %s: len=%d err=%v", c.name, len(rows.headroom), err)
			}
			got, gerr := s.Grant(ctx, grantOf(ws, MaxCreditShards*100))
			if gerr != nil || got.Refused != "" || len(got.Donors) != MaxCreditShards {
				t.Fatalf("Grant %s: donors=%d refused=%q err=%v", c.name, len(got.Donors), got.Refused, gerr)
			}
		} else {
			assertNonLocalSentinel(t, "readCreditRows "+c.name, err, c.want)
			_, gerr := s.Grant(ctx, grantOf(ws, 10))
			assertNonLocalSentinel(t, "Grant "+c.name, gerr, c.want)
		}
	}

	// readLeaseMoney (LocalError wrapping errTooManyCreditShards) and readGranted (bare errTooManyCreditShards).
	for _, c := range []struct {
		name   string
		shards []int64
		reject bool
	}{
		{"0..63", contiguousShards(MaxCreditShards), false},
		{"0..64", contiguousShards(MaxCreditShards + 1), true},
		{"-1", []int64{-1}, true},
		{"0,64", []int64{0, MaxCreditShards}, true},
	} {
		ws := storetest.UniqueID("ws")
		applyShards(ws, contiguousShards(MaxCreditShards))
		setRows(t, ws, map[string]any{"reserved": int64(10)})
		leaseID := storetest.UniqueID("l")
		total := seedLeaseWithDonors(ws, leaseID, c.shards)
		ref := LeaseRef{Workspace: ws, LeaseID: leaseID}
		retryReq := GrantRequest{Workspace: ws, LeaseID: leaseID, Region: "us-central1", Owner: owner, Amount: total}

		gotRetry, rerr := s.Grant(ctx, retryReq)
		gotCommit, _, cerr := s.Commit(ctx, []CommitRequest{{Ref: ref, AppliedSeq: 1, Money: []MoneyOp{Book(1, 0)}}})
		if !c.reject {
			if rerr != nil || gotRetry.Refused != "" || len(gotRetry.Donors) != MaxCreditShards {
				t.Fatalf("readGranted %s: donors=%d refused=%q err=%v", c.name, len(gotRetry.Donors), gotRetry.Refused, rerr)
			}
			if cerr != nil || len(gotCommit) != 1 || gotCommit[0].Refused != "" {
				t.Fatalf("readLeaseMoney %s: %+v %v", c.name, gotCommit, cerr)
			}
		} else {
			assertNonLocalSentinel(t, "readGranted "+c.name, rerr, errTooManyCreditShards)
			assertLocalSentinel(t, "readLeaseMoney "+c.name, cerr, errTooManyCreditShards)
		}
	}
}
