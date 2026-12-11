package store

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheCapReadsColumnsArePythonsReserves: the cap check reads the columns
// Python's reserve statement computes a row's room from, and the window
// columns ReadKeyWindows reads, in its order, after them; and it is one
// strong prefix read that writes nothing (docs/design/
// fast-admission-e2-soft-caps.md section 4.3). Held in the source, so it
// runs without the emulator.
func TestTheCapReadsColumnsArePythonsReserves(t *testing.T) {
	want := []string{"shard", "limit_micro", "usage", "byok_usage", "reserved", "include_byok", "day_usage",
		"day_start", "week_usage", "week_start", "month_usage", "month_start", "day_limit_micro", "week_limit_micro",
		"month_limit_micro"}
	if !slices.Equal(keyCapColumns, want) {
		t.Fatalf("the cap read's columns %q, want %q", keyCapColumns, want)
	}
	if !slices.Equal(keyCapColumns[6:], keyWindowColumns[1:]) {
		t.Fatal("the cap read's window columns are not ReadKeyWindows'")
	}
	read := funcSource(t, "keycap.go", "func (s *Store) ReadKeyCap(")
	if !strings.Contains(read, "ro := s.client.Single()\n") || strings.Contains(read, "TimestampBound") ||
		strings.Contains(read, "Staleness") {
		t.Fatal("ReadKeyCap must read with a plain s.client.Single(): a strong read")
	}
	if !strings.Contains(read, `ro.ReadWithOptions(ctx, "tr_key_limit", spanner.Key{keyHash}.AsPrefix(), keyCapColumns,`) ||
		!strings.Contains(read, "Limit: keywindow.MaxShards + 1") {
		t.Fatal("ReadKeyCap must read the key's prefix, bounded past the shards a key may have")
	}
	for _, write := range []string{"Apply(", "ReadWriteTransaction", "Mutation", "Update(", "BufferWrite"} {
		if strings.Contains(read, write) {
			t.Fatalf("ReadKeyCap writes (%s): the edge holds nothing on a key", write)
		}
	}
}

// TestReadKeyCapReadsTheKeysRows (docs/design/fast-admission-e2-soft-caps.md
// section 4.3): one read returns every row of the key, in shard order, the
// cap columns and the window columns as stored, NULL as not valid; not
// another key's (one whose hash the key's begins with included); a key with
// no rows reads none; and an empty key hash is refused before any read. The
// rows are what the check computes on: ten holds of room on the least row
// admit, one microdollar less passes near, and a cached shard count the rows
// have outgrown is refused.
func TestReadKeyCapReadsTheKeysRows(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	key, other := storetest.UniqueID("kh"), storetest.UniqueID("kh")
	longer := key + "0"
	day := time.Date(2026, 12, 2, 0, 0, 0, 0, time.UTC)
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		keyLimitRow(key, 0, map[string]any{"limit_micro": int64(6000), "usage": int64(1000), "byok_usage": int64(500),
			"reserved": int64(250), "include_byok": true, "day_usage": int64(700), "day_start": day,
			"day_limit_micro": int64(9000)}),
		keyLimitRow(key, 1, map[string]any{"limit_micro": int64(4000), "usage": int64(3000), "include_byok": true,
			"day_limit_micro": int64(9000)}),
		keyLimitRow(other, 0, map[string]any{"limit_micro": int64(1)}),
		keyLimitRow(longer, 0, map[string]any{"limit_micro": int64(2)}),
	}); err != nil {
		t.Fatal(err)
	}
	rows, err := s.ReadKeyCap(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	valid := func(v int64) spanner.NullInt64 { return spanner.NullInt64{Int64: v, Valid: true} }
	yes := spanner.NullBool{Bool: true, Valid: true}
	want := []keycap.Row{
		{Shard: 0, Limit: valid(6000), Usage: valid(1000), BYOKUsage: valid(500), Reserved: valid(250), IncludeBYOK: yes,
			Windows: keywindow.Row{Shard: 0, DayUsage: valid(700), DayStart: spanner.NullTime{Time: day, Valid: true},
				WeekUsage: valid(0), MonthUsage: valid(0), DayLimit: valid(9000)}},
		{Shard: 1, Limit: valid(4000), Usage: valid(3000), BYOKUsage: valid(0), Reserved: valid(0), IncludeBYOK: yes,
			Windows: keywindow.Row{Shard: 1, DayUsage: valid(0), WeekUsage: valid(0), MonthUsage: valid(0),
				DayLimit: valid(9000)}},
	}
	if len(rows) != len(want) {
		t.Fatalf("read %d rows: %+v", len(rows), rows)
	}
	for i := range want {
		g, w := rows[i], want[i]
		if g.Shard != w.Shard || g.Limit != w.Limit || g.Usage != w.Usage || g.BYOKUsage != w.BYOKUsage ||
			g.Reserved != w.Reserved || g.IncludeBYOK != w.IncludeBYOK || !sameRow(g.Windows, w.Windows) {
			t.Errorf("row %d: %+v, want %+v", i, g, w)
		}
	}
	// Row 0 leaves 6000-1000-500-250 = 4250, row 1 4000-3000 = 1000: the
	// least is 1000, ten holds of 100.
	if v := keycap.Check(10_000, 2, rows, 100, 0); !v.Admit() || v.Room != 1000 {
		t.Errorf("ten holds of room: %+v", v)
	}
	if v := keycap.Check(10_000, 2, rows, 101, 0); v.Pass != keycap.PassNear || v.Room != 1000 {
		t.Errorf("under ten holds: %+v", v)
	}
	// With what the node answered on the key lately on top: 500 and 50 fit
	// the 1000, 500 and 51 do not.
	if v := keycap.Check(10_000, 2, rows, 50, 500); !v.Admit() || v.Need != 1000 {
		t.Errorf("ten holds and the pending sum: %+v", v)
	}
	if v := keycap.Check(10_000, 2, rows, 50, 501); v.Pass != keycap.PassBusy || v.Room != 1000 {
		t.Errorf("one over with the pending sum: %+v", v)
	}
	// Python's own reserve still takes a hold of 1000 from row 1 and of
	// 4250 from row 0; nothing larger from either, 5250 from both together.
	if got := keycap.Refuses(10_000, 2, rows, 5250); got.Refuses || got.Why != keycap.RefusesRoom {
		t.Errorf("a hold the rows cover together: %+v", got)
	}
	if got := keycap.Refuses(10_000, 2, rows, 5251); !got.Refuses || got.Why != "" || got.Most != 4250 ||
		got.Pooled != 5250 {
		t.Errorf("a hold past the rows together: %+v", got)
	}
	// An edge that holds one shard for a key that now has two reads both.
	if v := keycap.Check(10_000, 1, rows, 1, 0); v.Pass != keycap.PassRows {
		t.Errorf("a stale shard count of 1 over 2 rows: %+v", v)
	}
	// The same rows serve the key's window check.
	limit := int64(9000)
	windows := []keywindow.Row{rows[0].Windows, rows[1].Windows}
	if v := keywindow.Evaluate(keywindow.Limits{Daily: &limit}, 2, windows, 100, day.Add(12*time.Hour)); !v.Admit() ||
		v.Remaining != 8300 {
		t.Errorf("the window check over the cap read's rows: %+v", v)
	}
	if rows, err := s.ReadKeyCap(ctx, storetest.UniqueID("kh")); err != nil || len(rows) != 0 {
		t.Errorf("a key with no rows: %+v, %v", rows, err)
	}
	if _, err := s.ReadKeyCap(ctx, ""); err == nil {
		t.Error("an empty key hash read")
	}
}

// TestReadKeyCapSeesASettleAndAHoldAtOnce: the read is strong, so usage a
// settle booked and a hold Python's reserve took are in the next read, and
// it leaves the row as it found it.
func TestReadKeyCapSeesASettleAndAHoldAtOnce(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	key := storetest.UniqueID("kh")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{keyLimitRow(key, 0, map[string]any{"limit_micro": int64(1000)})}); err != nil {
		t.Fatal(err)
	}
	for _, step := range []struct{ usage, reserved, room int64 }{{0, 0, 1000}, {300, 0, 700}, {300, 200, 500}, {450, 0, 550}} {
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_key_limit", map[string]any{
			"key_hash": key, "shard": int64(0), "usage": step.usage, "reserved": step.reserved})}); err != nil {
			t.Fatal(err)
		}
		rows, err := s.ReadKeyCap(ctx, key)
		if err != nil || len(rows) != 1 {
			t.Fatalf("after %+v: %+v, %v", step, rows, err)
		}
		if v := keycap.Check(1000, 1, rows, 0, 0); !v.Decided || v.Room != step.room {
			t.Errorf("after %+v: %+v", step, v)
		}
		// Nothing was held by the read: reserved is what was written.
		if rows[0].Reserved.Int64 != step.reserved || rows[0].Usage.Int64 != step.usage {
			t.Errorf("after %+v the row reads %+v", step, rows[0])
		}
	}
}
