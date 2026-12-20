package store

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// TestBurstsOnSharedHotKeysAcrossTurnedDays writes daily bursts of marked
// settles in packs across several workspaces and multi-shard hot keys over ten
// days crossing a week's and a month's end. Two stores on the same database
// take every pack concurrently, and one pack of each day is written again two
// days later. Every key's window sums, every follow-up row's total and
// generation, every settle's outcome and an empty quarantine are checked after
// each day.
func TestBurstsOnSharedHotKeysAcrossTurnedDays(t *testing.T) {
	type hotKey struct {
		workspace string
		keyHash   string
		shards    int64
	}
	keys := []hotKey{
		{workspace: "ws-burst-1", keyHash: "key-hot-a", shards: 4},
		{workspace: "ws-burst-1", keyHash: "key-hot-b", shards: 1},
		{workspace: "ws-burst-2", keyHash: "key-hot-c", shards: 3},
	}

	sA, db := isolatedCompareStore(t)
	sB, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	var bookAtA, bookAtB atomic.Int64
	sA.booksAt = func(time.Time) time.Time { return time.Unix(0, bookAtA.Load()).UTC() }
	sB.booksAt = func(time.Time) time.Time { return time.Unix(0, bookAtB.Load()).UTC() }
	setTime := func(at time.Time) {
		ns := at.UTC().UnixNano()
		bookAtA.Store(ns)
		bookAtB.Store(ns)
	}

	// Seed every key's counter shards at zero with unset windows so the first
	// day's burst starts each window from the test's clock.
	var keyMuts []*spanner.Mutation
	for _, k := range keys {
		for shard := range k.shards {
			keyMuts = append(keyMuts, keyRow(k.keyHash, shard, spanner.NullTime{}, map[string]any{
				"usage": int64(0), "byok_usage": int64(0),
				"day_usage": int64(0), "week_usage": int64(0), "month_usage": int64(0),
			}))
		}
	}
	apply(t, db, keyMuts...)

	// Ten days from Thursday 2026-11-26 through Saturday 2026-12-05 cross a
	// week boundary (Sunday 11-29 to Monday 11-30) and a month boundary
	// (Monday 11-30 to Tuesday 12-01).
	firstDay := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)
	const (
		days        = 10
		packsPerDay = 3
	)
	base := pythonSettles(t)[0]

	makeSettle := func(name, ws, key string, shard, charge int64, createdAt time.Time) (pythonSettle, WonSettle) {
		t.Helper()
		cloned := base.as(t, name)
		raw, err := json.Marshal(cloned)
		if err != nil {
			t.Fatal(err)
		}
		rewritten := strings.ReplaceAll(string(raw), "ws-vec-1", ws)
		rewritten = strings.ReplaceAll(rewritten, "key-vec-1", key)
		dec := json.NewDecoder(strings.NewReader(rewritten))
		dec.UseNumber()
		var p pythonSettle
		if err := dec.Decode(&p); err != nil {
			t.Fatal(err)
		}
		w := p.won(t)
		charging(t, &w, charge)
		w.Rows.UsageType = "Credits"
		w.Rows.Shard = shard
		w.Rows.Generation.CreatedAt = createdAt
		return p, w
	}

	type windowKey struct {
		keyHash string
		window  keywindow.Window
		start   time.Time
	}
	lifetimeTotal := map[string]int64{}
	windowTotal := map[windowKey]int64{}
	wsGen := map[string]int64{}
	wsLatest := map[string]struct {
		model, provider string
		calledAt        time.Time
	}{}
	keyFollowGen := map[followUpKey]int64{}
	dayPacks := make([][][]WonSettle, days)

	ctx := context.Background()

	// replayLate writes pack 0 of oldDay again at replayTime and verifies every
	// winner is found already written with no change to any table.
	replayLate := func(oldDay int, replayTime time.Time) {
		t.Helper()
		setTime(replayTime)
		before := whole(t, db)
		pack := dayPacks[oldDay][0]
		got, err := sA.WriteSettles(ctx, pack)
		if err != nil {
			t.Fatalf("late replay of day %d at %v: %v", oldDay, replayTime, err)
		}
		want := results(slices.Repeat([]SettleDone{SettleAlready}, len(pack))...)
		if !slices.Equal(got.Winners, want) || got.Missed != nil {
			t.Fatalf("late replay of day %d: got %+v, want all already with no missed usage", oldDay, got)
		}
		same(t, whole(t, db), before)
		if kept := readQuarantine(t, db); len(kept) != 0 {
			t.Fatalf("late replay of day %d left quarantine entries: %+v", oldDay, kept)
		}
	}

	for d := range days {
		dayTime := firstDay.AddDate(0, 0, d)
		dayFloor, weekFloor, monthFloor := keywindow.Floors(dayTime)
		setTime(dayTime)

		var admit []spanner.Statement
		packs := make([][]WonSettle, packsPerDay)
		for p := range packsPerDay {
			type spec struct {
				hk    hotKey
				shard int64
			}
			// On the week-turn and month-turn days (days 4 and 5), hit only a
			// subset of multi-shard keys' shards so untouched stale shards sit
			// beside freshly turned shards in tr_key_limit.
			var specs []spec
			if d == 4 || d == 5 {
				specs = []spec{
					{keys[0], int64(p % 2)},
					{keys[0], int64((p + 1) % 2)},
					{keys[1], 0},
					{keys[2], 0},
					{keys[2], 0},
				}
			} else {
				specs = []spec{
					{keys[0], int64((d + p) % int(keys[0].shards))},
					{keys[0], int64((d + p + 1) % int(keys[0].shards))},
					{keys[1], 0},
					{keys[2], int64((d + p) % int(keys[2].shards))},
					{keys[2], int64((d + p + 1) % int(keys[2].shards))},
				}
			}

			pack := make([]WonSettle, len(specs))
			wsTouched := map[string]bool{}
			keyTouched := map[followUpKey]bool{}
			for i, sp := range specs {
				name := fmt.Sprintf("d%d-p%d-s%d", d, p, i)
				charge := int64(100 + 17*d + 7*p + 3*i)
				createdAt := dayTime.Add(time.Duration(p*len(specs)+i) * time.Second)
				ps, w := makeSettle(name, sp.hk.workspace, sp.hk.keyHash, sp.shard, charge, createdAt)
				for _, stmt := range ps.Authorize {
					admit = append(admit, stmt.with(t, nil))
				}
				pack[i] = w

				lifetimeTotal[sp.hk.keyHash] += charge
				for j, win := range keywindow.Windows {
					fl := [3]time.Time{dayFloor, weekFloor, monthFloor}[j]
					windowTotal[windowKey{sp.hk.keyHash, win, fl}] += charge
					fk := followUpKey{sp.hk.workspace, sp.hk.keyHash, win, fl}
					keyTouched[fk] = true
				}
				wsTouched[sp.hk.workspace] = true
				prev := wsLatest[sp.hk.workspace]
				if !prev.calledAt.After(createdAt) {
					wsLatest[sp.hk.workspace] = struct {
						model, provider string
						calledAt        time.Time
					}{w.Rows.Model, w.Rows.Provider, createdAt}
				}
			}
			for ws := range wsTouched {
				wsGen[ws]++
			}
			for fk := range keyTouched {
				keyFollowGen[fk]++
			}
			packs[p] = pack
		}
		admit = append(admit, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE lease_mark IS NULL`,
		})
		run(t, db, admit...)
		dayPacks[d] = packs

		// Both workers write every pack of the day concurrently. On even days
		// they walk packs in the same order to race on the same pack; on odd
		// days they walk in opposite orders to race across different packs
		// sharing the same hot keys.
		resA := make([]SettleWrites, packsPerDay)
		resB := make([]SettleWrites, packsPerDay)
		errA := make([]error, packsPerDay)
		errB := make([]error, packsPerDay)
		start := make(chan struct{})
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			<-start
			for p := range packsPerDay {
				resA[p], errA[p] = sA.WriteSettles(ctx, packs[p])
			}
		}()
		go func() {
			defer wg.Done()
			<-start
			for idx := range packsPerDay {
				p := idx
				if d%2 == 1 {
					p = packsPerDay - 1 - idx
				}
				resB[p], errB[p] = sB.WriteSettles(ctx, packs[p])
			}
		}()
		close(start)
		wg.Wait()

		for p := range packsPerDay {
			if errA[p] != nil || errB[p] != nil {
				t.Fatalf("day %d pack %d errors: workerA=%v workerB=%v", d, p, errA[p], errB[p])
			}
			if resA[p].Missed != nil || resB[p].Missed != nil {
				t.Fatalf("day %d pack %d missed usage: workerA=%+v workerB=%+v", d, p, resA[p].Missed, resB[p].Missed)
			}
			for i := range packs[p] {
				a, b := resA[p].Winners[i], resB[p].Winners[i]
				if a.Reason != "" || b.Reason != "" {
					t.Fatalf("day %d pack %d settle %d unexpected reason: a=%+v b=%+v", d, p, i, a, b)
				}
				oneWritten := (a.Done == SettleWritten && b.Done == SettleAlready) ||
					(a.Done == SettleAlready && b.Done == SettleWritten)
				if !oneWritten {
					t.Fatalf("day %d pack %d settle %d: workerA=%+v workerB=%+v, want one written and one already",
						d, p, i, a, b)
				}
			}
		}

		// Replay one pack from two days earlier on this day.
		if d >= 2 {
			replayLate(d-2, dayTime)
		}

		// Verify every key's usage across all its shards for lifetime, day,
		// week and month.
		for _, hk := range keys {
			var gotLife, gotDay, gotWeek, gotMonth int64
			for shard := range hk.shards {
				u := keyUsage(t, db, hk.keyHash, shard)
				gotLife += u[0]
				if u[1] != 0 {
					t.Fatalf("day %d key %s shard %d byok_usage=%d, want 0", d, hk.keyHash, shard, u[1])
				}
				row, err := db.Single().ReadRow(ctx, "tr_key_limit", spanner.Key{hk.keyHash, shard},
					[]string{"day_start", "week_start", "month_start"})
				if err != nil {
					t.Fatalf("day %d read starts for %s shard %d: %v", d, hk.keyHash, shard, err)
				}
				var ds, ws, ms spanner.NullTime
				if err := row.Columns(&ds, &ws, &ms); err != nil {
					t.Fatal(err)
				}
				if ds.Valid && !ds.Time.Before(dayFloor) {
					gotDay += u[2]
				}
				if ws.Valid && !ws.Time.Before(weekFloor) {
					gotWeek += u[3]
				}
				if ms.Valid && !ms.Time.Before(monthFloor) {
					gotMonth += u[4]
				}
			}
			wantLife := lifetimeTotal[hk.keyHash]
			wantDay := windowTotal[windowKey{hk.keyHash, keywindow.Daily, dayFloor}]
			wantWeek := windowTotal[windowKey{hk.keyHash, keywindow.Weekly, weekFloor}]
			wantMonth := windowTotal[windowKey{hk.keyHash, keywindow.Monthly, monthFloor}]
			if gotLife != wantLife || gotDay != wantDay || gotWeek != wantWeek || gotMonth != wantMonth {
				t.Fatalf("day %d key %s usage (life, day, week, month) = (%d, %d, %d, %d), want (%d, %d, %d, %d)",
					d, hk.keyHash, gotLife, gotDay, gotWeek, gotMonth, wantLife, wantDay, wantWeek, wantMonth)
			}
		}

		// Verify tr_settle_followup has every workspace and key-window row due
		// with exact totals and generations, and no extras.
		gotChecks := checks(t, db, false)
		wantCount := len(wsGen) + len(keyFollowGen)
		if len(gotChecks) != wantCount {
			t.Fatalf("day %d follow-up row count = %d, want %d", d, len(gotChecks), wantCount)
		}
		for ws, gen := range wsGen {
			k := followUpOf(ws)
			f, ok := gotChecks[k]
			if !ok {
				t.Fatalf("day %d missing workspace follow-up row for %s", d, ws)
			}
			latest := wsLatest[ws]
			if !f.dueAt.Valid || !f.pendingSince.Valid || f.alerted || f.generation != gen ||
				f.refill != whole64(gen) || f.model != text(latest.model) || f.provider != text(latest.provider) ||
				!f.calledAt.Valid || !f.calledAt.Time.Equal(latest.calledAt) {
				t.Fatalf("day %d workspace follow-up %s = %+v, want gen=%d latest=%+v", d, ws, f, gen, latest)
			}
		}
		for fk, gen := range keyFollowGen {
			f, ok := gotChecks[fk]
			if !ok {
				t.Fatalf("day %d missing key follow-up row %+v", d, fk)
			}
			wantTotal := windowTotal[windowKey{fk.keyHash, fk.window, fk.start}]
			if !f.dueAt.Valid || !f.pendingSince.Valid || f.alerted || f.generation != gen ||
				f.total != whole64(wantTotal) {
				t.Fatalf("day %d key follow-up %+v = %+v, want gen=%d total=%d", d, fk, f, gen, wantTotal)
			}
		}

		// Verify nothing is in tr_lease_quarantine.
		if kept := readQuarantine(t, db); len(kept) != 0 {
			t.Fatalf("day %d quarantine not empty: %+v", d, kept)
		}
	}

	// Finish the late replay two days later for the final two days so every day
	// has a pack written once more two days later.
	for d := days - 2; d < days; d++ {
		replayLate(d, firstDay.AddDate(0, 0, d+2))
	}
}
