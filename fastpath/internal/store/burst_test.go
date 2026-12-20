package store

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

var updateBurstFollowups = flag.Bool("update", false, "rewrite the burst follow-up fixture")

func utcDay(year int, month time.Month, day int) time.Time {
	return time.Date(year, month, day, 0, 0, 0, 0, time.UTC)
}

func makeBurstSettle(
	t *testing.T, base pythonSettle, name, ws, key string, shard, charge int64, createdAt time.Time,
) (pythonSettle, WonSettle, string) {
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
	return p, w, p.Settle[1].text("rid")
}

func decodeJSONMap(t *testing.T, text string) map[string]any {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var out map[string]any
	if err := dec.Decode(&out); err != nil {
		t.Fatalf("decode JSON payload: %v", err)
	}
	return out
}

type burstFollowUpFixture struct {
	Version     int                       `json:"version"`
	Generator   string                    `json:"generator"`
	Description string                    `json:"description"`
	WorkspaceID string                    `json:"workspace_id"`
	KeyHash     string                    `json:"key_hash"`
	Bursts      []burstFollowUpFixtureSet `json:"bursts"`
}

type burstFollowUpFixtureSet struct {
	Name string                    `json:"name"`
	At   string                    `json:"at"`
	Rows []burstFollowUpFixtureRow `json:"rows"`
}

type burstFollowUpFixtureRow struct {
	WorkspaceID      string  `json:"workspace_id"`
	KeyHash          string  `json:"key_hash"`
	SpendWindow      string  `json:"spend_window"`
	WindowStart      string  `json:"window_start"`
	Generation       int64   `json:"generation"`
	DueAt            *string `json:"due_at"`
	PendingSince     *string `json:"pending_since"`
	ClaimID          *string `json:"claim_id"`
	ClaimedUntil     *string `json:"claimed_until"`
	RefillGeneration *int64  `json:"refill_generation"`
	Model            *string `json:"model"`
	Provider         *string `json:"provider"`
	CalledAt         *string `json:"called_at"`
	Total            *int64  `json:"total"`
	Alerted          bool    `json:"alerted"`
}

func serializeBurstFollowUpRows(
	t *testing.T, rows map[followUpKey]followUp, rawTime time.Time, fixedTime time.Time,
) []burstFollowUpFixtureRow {
	t.Helper()
	formatTime := func(ts time.Time) string {
		return ts.UTC().Format(time.RFC3339Nano)
	}
	formatNullTime := func(nt spanner.NullTime) *string {
		if !nt.Valid {
			return nil
		}
		s := formatTime(nt.Time)
		return &s
	}
	formatBookedTime := func(nt spanner.NullTime, label string) *string {
		if !nt.Valid {
			t.Fatalf("%s is null; want %v", label, rawTime)
		}
		if !nt.Time.Equal(rawTime) {
			t.Fatalf("%s = %v; want %v", label, nt.Time, rawTime)
		}
		s := formatTime(fixedTime)
		return &s
	}
	formatNullString := func(ns spanner.NullString) *string {
		if !ns.Valid {
			return nil
		}
		s := ns.StringVal
		return &s
	}
	formatNullInt64 := func(ni spanner.NullInt64) *int64 {
		if !ni.Valid {
			return nil
		}
		v := ni.Int64
		return &v
	}

	keys := make([]followUpKey, 0, len(rows))
	for k := range rows {
		keys = append(keys, k)
	}
	slices.SortFunc(keys, func(a, b followUpKey) int {
		return cmp.Or(
			cmp.Compare(a.workspace, b.workspace),
			cmp.Compare(a.keyHash, b.keyHash),
			cmp.Compare(a.window, b.window),
			a.start.Compare(b.start),
		)
	})
	out := make([]burstFollowUpFixtureRow, 0, len(keys))
	for _, k := range keys {
		f := rows[k]
		if !f.dueAt.Valid {
			continue
		}
		out = append(out, burstFollowUpFixtureRow{
			WorkspaceID:      k.workspace,
			KeyHash:          k.keyHash,
			SpendWindow:      string(k.window),
			WindowStart:      formatTime(k.start),
			Generation:       f.generation,
			DueAt:            formatBookedTime(f.dueAt, "due_at"),
			PendingSince:     formatBookedTime(f.pendingSince, "pending_since"),
			ClaimID:          formatNullString(f.claimID),
			ClaimedUntil:     formatNullTime(f.claimedUntil),
			RefillGeneration: formatNullInt64(f.refill),
			Model:            formatNullString(f.model),
			Provider:         formatNullString(f.provider),
			CalledAt:         formatNullTime(f.calledAt),
			Total:            formatNullInt64(f.total),
			Alerted:          f.alerted,
		})
	}
	return out
}

// TestBurstsOnSharedHotKeysAcrossTurnedDays writes daily bursts of marked
// settles in packs across several workspaces and multi-shard hot keys over ten
// days crossing a week's and a month's end. Two stores on the same database
// meet inside their transactions on every unsettled pack, and one pack of each
// day is written again two days later. Every winner's authorization,
// reservation, generation, analytics outbox events, key counters, window
// starts, follow-up rows and an empty quarantine are checked after each day.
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

	_, db := isolatedCompareStore(t)
	var onReqA, onReqB atomic.Pointer[func(any)]
	sA := listening(t, db, func(req any) {
		if fn := onReqA.Load(); fn != nil {
			(*fn)(req)
		}
	})
	sB := listening(t, db, func(req any) {
		if fn := onReqB.Load(); fn != nil {
			(*fn)(req)
		}
	})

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

	// Ten days from Thursday 2026-11-26 through Saturday 2026-12-05 cross an
	// ISO week boundary (Sunday 11-29 to Monday 11-30) and a month boundary
	// (Monday 11-30 to Tuesday 12-01). Every UTC floor and expected key total is
	// written explicitly rather than derived from keywindow.Floors.
	type burstDay struct {
		at          time.Time
		floors      [3]time.Time // UTC day, ISO week from Monday, month.
		turned      [3]bool      // Windows that turn relative to the prior day.
		dayTotals   [3]int64     // Expected daily totals for keys 0, 1, 2.
		weekTotals  [3]int64     // Expected weekly totals for keys 0, 1, 2.
		monthTotals [3]int64     // Expected monthly totals for keys 0, 1, 2.
		lifeTotals  [3]int64     // Expected lifetime totals for keys 0, 1, 2.
	}
	schedule := []burstDay{
		{
			at:          time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 11, 26), utcDay(2026, 11, 23), utcDay(2026, 11, 1)},
			dayTotals:   [3]int64{651, 339, 705},
			weekTotals:  [3]int64{651, 339, 705},
			monthTotals: [3]int64{651, 339, 705},
			lifeTotals:  [3]int64{651, 339, 705},
		},
		{
			at:          time.Date(2026, 11, 27, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 11, 27), utcDay(2026, 11, 23), utcDay(2026, 11, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{753, 390, 807},
			weekTotals:  [3]int64{1404, 729, 1512},
			monthTotals: [3]int64{1404, 729, 1512},
			lifeTotals:  [3]int64{1404, 729, 1512},
		},
		{
			at:          time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 11, 28), utcDay(2026, 11, 23), utcDay(2026, 11, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{855, 441, 909},
			weekTotals:  [3]int64{2259, 1170, 2421},
			monthTotals: [3]int64{2259, 1170, 2421},
			lifeTotals:  [3]int64{2259, 1170, 2421},
		},
		{
			at:          time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 11, 29), utcDay(2026, 11, 23), utcDay(2026, 11, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{957, 492, 1011},
			weekTotals:  [3]int64{3216, 1662, 3432},
			monthTotals: [3]int64{3216, 1662, 3432},
			lifeTotals:  [3]int64{3216, 1662, 3432},
		},
		// Sunday 2026-11-29 to Monday 2026-11-30: day and ISO week turn; month stays.
		{
			at:          time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 11, 30), utcDay(2026, 11, 30), utcDay(2026, 11, 1)},
			turned:      [3]bool{true, true, false},
			dayTotals:   [3]int64{1059, 543, 1113},
			weekTotals:  [3]int64{1059, 543, 1113},
			monthTotals: [3]int64{4275, 2205, 4545},
			lifeTotals:  [3]int64{4275, 2205, 4545},
		},
		// Monday 2026-11-30 to Tuesday 2026-12-01: day and month turn; ISO week stays.
		{
			at:          time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 12, 1), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:      [3]bool{true, false, true},
			dayTotals:   [3]int64{1161, 594, 1215},
			weekTotals:  [3]int64{2220, 1137, 2328},
			monthTotals: [3]int64{1161, 594, 1215},
			lifeTotals:  [3]int64{5436, 2799, 5760},
		},
		{
			at:          time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 12, 2), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{1263, 645, 1317},
			weekTotals:  [3]int64{3483, 1782, 3645},
			monthTotals: [3]int64{2424, 1239, 2532},
			lifeTotals:  [3]int64{6699, 3444, 7077},
		},
		{
			at:          time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 12, 3), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{1365, 696, 1419},
			weekTotals:  [3]int64{4848, 2478, 5064},
			monthTotals: [3]int64{3789, 1935, 3951},
			lifeTotals:  [3]int64{8064, 4140, 8496},
		},
		{
			at:          time.Date(2026, 12, 4, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 12, 4), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{1467, 747, 1521},
			weekTotals:  [3]int64{6315, 3225, 6585},
			monthTotals: [3]int64{5256, 2682, 5472},
			lifeTotals:  [3]int64{9531, 4887, 10017},
		},
		{
			at:          time.Date(2026, 12, 5, 12, 0, 0, 0, time.UTC),
			floors:      [3]time.Time{utcDay(2026, 12, 5), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:      [3]bool{true, false, false},
			dayTotals:   [3]int64{1569, 798, 1623},
			weekTotals:  [3]int64{7884, 4023, 8208},
			monthTotals: [3]int64{6825, 3480, 7095},
			lifeTotals:  [3]int64{11100, 5685, 11640},
		},
	}

	const packsPerDay = 3
	base := pythonSettles(t)[0]

	type expectedWinner struct {
		won           WonSettle
		reservationID string
		commitTS      time.Time
		day, pack     int
	}
	var allWinners []expectedWinner
	dayPacks := make([][][]WonSettle, len(schedule))

	shardTouched := map[keyShard]bool{}
	shardStarts := map[keyShard][3]time.Time{}
	shardWindowUsage := map[keyShard][3]int64{}
	shardLifeUsage := map[keyShard]int64{}

	wantFollowUps := map[followUpKey]followUp{}
	firstPending := map[followUpKey]time.Time{}

	ctx := context.Background()

	// replayLate writes pack 0 of oldDay again at replayTime and verifies every
	// winner is found already written with no change to any table.
	replayLate := func(oldDay int, replayTime time.Time) {
		t.Helper()
		sA.booksAt = func(time.Time) time.Time {
			t.Errorf("late replay of day %d entered bookKeyUsage", oldDay)
			return replayTime
		}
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

	for d, day := range schedule {
		var admit []spanner.Statement
		packs := make([][]WonSettle, packsPerDay)
		dayResIDs := make([][]string, packsPerDay)
		dayLatest := map[string]struct {
			model, provider string
			calledAt        time.Time
		}{}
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
			resIDs := make([]string, len(specs))
			for i, sp := range specs {
				name := fmt.Sprintf("d%d-p%d-s%d", d, p, i)
				charge := int64(100 + 17*d + 7*p + 3*i)
				createdAt := day.at.Add(time.Duration(p*len(specs)+i) * time.Second)
				ps, w, resID := makeBurstSettle(t, base, name, sp.hk.workspace, sp.hk.keyHash, sp.shard, charge, createdAt)
				for _, stmt := range ps.Authorize {
					admit = append(admit, stmt.with(t, nil))
				}
				pack[i] = w
				resIDs[i] = resID

				ks := keyShard{sp.hk.keyHash, sp.shard}
				prevStarts := shardStarts[ks]
				u := shardWindowUsage[ks]
				for j := range 3 {
					if !shardTouched[ks] || !prevStarts[j].Equal(day.floors[j]) {
						u[j] = charge
					} else {
						u[j] += charge
					}
				}
				shardTouched[ks] = true
				shardStarts[ks] = day.floors
				shardWindowUsage[ks] = u
				shardLifeUsage[ks] += charge

				prev := dayLatest[sp.hk.workspace]
				if !prev.calledAt.After(createdAt) {
					dayLatest[sp.hk.workspace] = struct {
						model, provider string
						calledAt        time.Time
					}{w.Rows.Model, w.Rows.Provider, createdAt}
				}
			}
			packs[p] = pack
			dayResIDs[p] = resIDs
		}
		admit = append(admit, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE lease_mark IS NULL`,
		})
		run(t, db, admit...)
		dayPacks[d] = packs

		// Both workers execute packs concurrently and hold inside their
		// transactions at booksAt until the other worker has also begun on
		// every step where both packs are unsettled. On even days they race on
		// the same pack; on odd days step 0 races across distinct packs sharing
		// the same hot keys, step 1 races on the middle pack, and step 2 sees
		// the packs already settled in step 0.
		resA := make([]SettleWrites, packsPerDay)
		resB := make([]SettleWrites, packsPerDay)
		errA := make([]error, packsPerDay)
		errB := make([]error, packsPerDay)
		for idx := range packsPerDay {
			pA := idx
			pB := idx
			if d%2 == 1 {
				pB = packsPerDay - 1 - idx
			}
			shouldMeet := d%2 == 0 || idx < 2
			aBegun := make(chan struct{})
			bBegun := make(chan struct{})
			var aBegunOnce, bBegunOnce sync.Once
			signalABegun := func() { aBegunOnce.Do(func() { close(aBegun) }) }
			signalBBegun := func() { bBegunOnce.Do(func() { close(bBegun) }) }
			var entered atomic.Int32
			var aWaiting, bWaiting, met atomic.Bool
			var aCalls, bCalls atomic.Int32
			isTxnRPC := func(req any) bool {
				switch req.(type) {
				case *sppb.ReadRequest, *sppb.ExecuteSqlRequest, *sppb.ExecuteBatchDmlRequest,
					*sppb.BeginTransactionRequest, *sppb.CommitRequest:
					return true
				}
				return false
			}
			if shouldMeet {
				watchA := func(req any) {
					if bWaiting.Load() && isTxnRPC(req) {
						met.Store(true)
						signalABegun()
					}
				}
				watchB := func(req any) {
					if aWaiting.Load() && isTxnRPC(req) {
						met.Store(true)
						signalBBegun()
					}
				}
				onReqA.Store(&watchA)
				onReqB.Store(&watchB)
				sA.booksAt = func(time.Time) time.Time {
					aCalls.Add(1)
					if entered.Add(1) == 1 {
						aWaiting.Store(true)
						select {
						case <-bBegun:
						case <-time.After(guard):
							t.Errorf("day %d step %d: worker A timed out waiting for worker B to begin", d, idx)
						}
						aWaiting.Store(false)
					}
					return day.at
				}
				sB.booksAt = func(time.Time) time.Time {
					bCalls.Add(1)
					if entered.Add(1) == 1 {
						bWaiting.Store(true)
						select {
						case <-aBegun:
						case <-time.After(guard):
							t.Errorf("day %d step %d: worker B timed out waiting for worker A to begin", d, idx)
						}
						bWaiting.Store(false)
					}
					return day.at
				}
			} else {
				onReqA.Store(nil)
				onReqB.Store(nil)
				sA.booksAt = func(time.Time) time.Time {
					aCalls.Add(1)
					return day.at
				}
				sB.booksAt = func(time.Time) time.Time {
					bCalls.Add(1)
					return day.at
				}
			}

			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				defer signalABegun()
				resA[pA], errA[pA] = sA.WriteSettles(ctx, packs[pA])
			}()
			go func() {
				defer wg.Done()
				defer signalBBegun()
				resB[pB], errB[pB] = sB.WriteSettles(ctx, packs[pB])
			}()
			wg.Wait()
			onReqA.Store(nil)
			onReqB.Store(nil)

			if shouldMeet {
				if !met.Load() {
					t.Fatalf("day %d step %d: workers did not overlap in their transactions (aCalls=%d bCalls=%d)",
						d, idx, aCalls.Load(), bCalls.Load())
				}
			} else if aCalls.Load() != 0 || bCalls.Load() != 0 {
				t.Fatalf("day %d step %d: already settled packs called booksAt: aCalls=%d bCalls=%d",
					d, idx, aCalls.Load(), bCalls.Load())
			}
		}

		for p := range packsPerDay {
			if errA[p] != nil || errB[p] != nil {
				t.Fatalf("day %d pack %d errors: workerA=%v workerB=%v", d, p, errA[p], errB[p])
			}
			if resA[p].Missed != nil || resB[p].Missed != nil {
				t.Fatalf("day %d pack %d missed usage: workerA=%+v workerB=%+v", d, p, resA[p].Missed, resB[p].Missed)
			}
			for i, w := range packs[p] {
				a, b := resA[p].Winners[i], resB[p].Winners[i]
				if a.Reason != "" || b.Reason != "" {
					t.Fatalf("day %d pack %d settle %d unexpected reason: a=%+v b=%+v", d, p, i, a, b)
				}
				var winCommitTS time.Time
				switch {
				case a.Done == SettleWritten && b.Done == SettleAlready:
					winCommitTS = resA[p].CommitTS
				case a.Done == SettleAlready && b.Done == SettleWritten:
					winCommitTS = resB[p].CommitTS
				default:
					t.Fatalf("day %d pack %d settle %d: workerA=%+v workerB=%+v, want one written and one already",
						d, p, i, a, b)
				}
				if winCommitTS.IsZero() {
					t.Fatalf("day %d pack %d settle %d: winning commit timestamp is zero", d, p, i)
				}
				allWinners = append(allWinners, expectedWinner{
					won:           w,
					reservationID: dayResIDs[p][i],
					commitTS:      winCommitTS,
					day:           d,
					pack:          p,
				})
			}
		}

		// Read back and verify every persisted authorization, reservation,
		// generation, activity outbox and benchmark outbox row for every winner
		// written through this day.
		packTerminalAt := func() map[int]time.Time {
			ro := db.ReadOnlyTransaction()
			defer ro.Close()

			type authRow struct {
				workspaceID, keyHash, reservationID, leaseID string
				leaseMark                                    spanner.NullString
				settled                                      bool
				outcome                                      spanner.NullString
				cost                                         spanner.NullInt64
				gatewayRequestID                             spanner.NullString
				origins                                      []string
				terminalAt                                   spanner.NullTime
				zeroReapAt                                   spanner.NullTime
				finalizedGenID                               spanner.NullString
				payload                                      string
			}
			auths := map[string]authRow{}
			if err := ro.Read(ctx, "tr_gateway_authorization", spanner.AllKeys(), []string{
				"authorization_id", "workspace_id", "key_hash", "reservation_id", "lease_id", "lease_mark",
				"settled", "finalization_outcome", "finalized_cost_microdollars", "gateway_request_id",
				"settle_origins", "terminal_at", "zero_reap_at", "finalized_generation_id", "payload",
			}).Do(func(row *spanner.Row) error {
				var id string
				var got authRow
				if err := row.Columns(&id, &got.workspaceID, &got.keyHash, &got.reservationID, &got.leaseID, &got.leaseMark,
					&got.settled, &got.outcome, &got.cost, &got.gatewayRequestID, &got.origins,
					&got.terminalAt, &got.zeroReapAt, &got.finalizedGenID, &got.payload); err != nil {
					return err
				}
				auths[id] = got
				return nil
			}); err != nil {
				t.Fatalf("day %d read tr_gateway_authorization: %v", d, err)
			}

			type resRow struct {
				authID, workspaceID, keyHash string
				settled                      bool
				actualMicro                  spanner.NullInt64
				usageType                    spanner.NullString
				terminalAt                   spanner.NullTime
			}
			reservations := map[string]resRow{}
			if err := ro.Read(ctx, "tr_reservation", spanner.AllKeys(), []string{
				"reservation_id", "authorization_id", "workspace_id", "key_hash",
				"settled", "actual_micro", "settled_usage_type", "terminal_at",
			}).Do(func(row *spanner.Row) error {
				var id string
				var got resRow
				if err := row.Columns(&id, &got.authID, &got.workspaceID, &got.keyHash,
					&got.settled, &got.actualMicro, &got.usageType, &got.terminalAt); err != nil {
					return err
				}
				reservations[id] = got
				return nil
			}); err != nil {
				t.Fatalf("day %d read tr_reservation: %v", d, err)
			}

			type genRow struct {
				workspaceID, keyHash string
				createdAt            time.Time
				terminalAt           time.Time
				payload              string
			}
			generations := map[string]genRow{}
			if err := ro.Read(ctx, "tr_generation", spanner.AllKeys(), []string{
				"generation_id", "workspace_id", "key_hash", "created_at", "terminal_at", "payload",
			}).Do(func(row *spanner.Row) error {
				var id string
				var got genRow
				if err := row.Columns(&id, &got.workspaceID, &got.keyHash, &got.createdAt, &got.terminalAt, &got.payload); err != nil {
					return err
				}
				generations[id] = got
				return nil
			}); err != nil {
				t.Fatalf("day %d read tr_generation: %v", d, err)
			}

			type activityRow struct {
				shard    int64
				commitTS time.Time
				kind     string
				payload  string
			}
			activities := map[string]activityRow{}
			if err := ro.Read(ctx, "tr_operational_analytics_outbox", spanner.AllKeys(), []string{
				"shard", "commit_ts", "event_kind", "event_id", "payload",
			}).Do(func(row *spanner.Row) error {
				var id string
				var got activityRow
				if err := row.Columns(&got.shard, &got.commitTS, &got.kind, &id, &got.payload); err != nil {
					return err
				}
				if _, dup := activities[id]; dup {
					t.Fatalf("day %d duplicate operational activity event %s", d, id)
				}
				activities[id] = got
				return nil
			}); err != nil {
				t.Fatalf("day %d read tr_operational_analytics_outbox: %v", d, err)
			}

			type benchRow struct {
				shard    int64
				commitTS time.Time
				payload  string
			}
			benchmarks := map[string]benchRow{}
			if err := ro.Read(ctx, "tr_analytics_outbox", spanner.AllKeys(), []string{
				"shard", "commit_ts", "event_id", "payload",
			}).Do(func(row *spanner.Row) error {
				var id string
				var got benchRow
				if err := row.Columns(&got.shard, &got.commitTS, &id, &got.payload); err != nil {
					return err
				}
				if _, dup := benchmarks[id]; dup {
					t.Fatalf("day %d duplicate benchmark event %s", d, id)
				}
				benchmarks[id] = got
				return nil
			}); err != nil {
				t.Fatalf("day %d read tr_analytics_outbox: %v", d, err)
			}

			wantBenchmarks := 0
			for _, ew := range allWinners {
				if ew.won.Rows.Benchmark != nil {
					wantBenchmarks++
				}
			}
			if len(auths) != len(allWinners) || len(reservations) != len(allWinners) ||
				len(generations) != len(allWinners) || len(activities) != len(allWinners) ||
				len(benchmarks) != wantBenchmarks {
				t.Fatalf("day %d row counts (auth, res, gen, activity, benchmark) = (%d, %d, %d, %d, %d), want (%d, %d, %d, %d, %d)",
					d, len(auths), len(reservations), len(generations), len(activities), len(benchmarks),
					len(allWinners), len(allWinners), len(allWinners), len(allWinners), wantBenchmarks)
			}

			packTerms := map[int]time.Time{}
			for _, ew := range allWinners {
				w := ew.won

				ar, ok := auths[w.Row]
				if !ok {
					t.Fatalf("day %d missing tr_gateway_authorization row for %s", d, w.Row)
				}
				if ar.workspaceID != w.Ref.Workspace || ar.keyHash != w.Rows.KeyHash ||
					ar.reservationID != ew.reservationID || ar.leaseID != w.Ref.LeaseID ||
					ar.leaseMark != text("settle") || !ar.settled || ar.outcome != text("settled") ||
					ar.cost != whole64(w.Winner.Charge) || ar.gatewayRequestID != w.Rows.GatewayRequestID ||
					!slices.Equal(ar.origins, w.Rows.Origins) || !ar.terminalAt.Valid ||
					ar.terminalAt.Time.IsZero() || ar.terminalAt.Time.After(ew.commitTS) ||
					ar.zeroReapAt.Valid || ar.finalizedGenID.Valid {
					t.Fatalf("day %d authorization %s = %+v, want settled charge=%d commitTS<=%v",
						d, w.Row, ar, w.Winner.Charge, ew.commitTS)
				}
				if ew.day == d {
					if !reflect.DeepEqual(decodeJSONMap(t, ar.payload), decodeJSONMap(t, w.Payload)) {
						t.Fatalf("day %d authorization %s payload mismatch:\ngot:  %s\nwant: %s", d, w.Row, ar.payload, w.Payload)
					}
					if prev, has := packTerms[ew.pack]; !has {
						packTerms[ew.pack] = ar.terminalAt.Time.UTC()
					} else if !prev.Equal(ar.terminalAt.Time) {
						t.Fatalf("day %d pack %d terminal_at mismatch: %v vs %v", d, ew.pack, ar.terminalAt.Time, prev)
					}
				}

				rr, ok := reservations[ew.reservationID]
				if !ok {
					t.Fatalf("day %d missing tr_reservation row for %s", d, ew.reservationID)
				}
				if rr.authID != w.Row || rr.workspaceID != w.Ref.Workspace || rr.keyHash != w.Rows.KeyHash ||
					!rr.settled || rr.actualMicro != whole64(0) || rr.usageType != text(w.Rows.UsageType) ||
					!rr.terminalAt.Valid || !rr.terminalAt.Time.Equal(ar.terminalAt.Time) {
					t.Fatalf("day %d reservation %s = %+v, want settled usageType=%s terminalAt=%v",
						d, ew.reservationID, rr, w.Rows.UsageType, ar.terminalAt.Time)
				}

				gr, ok := generations[w.Rows.Generation.ID]
				if !ok {
					t.Fatalf("day %d missing tr_generation row for %s", d, w.Rows.Generation.ID)
				}
				if gr.workspaceID != w.Rows.Generation.WorkspaceID || gr.keyHash != w.Rows.Generation.KeyHash ||
					!gr.createdAt.Equal(w.Rows.Generation.CreatedAt) || !gr.terminalAt.Equal(ar.terminalAt.Time) ||
					gr.payload != w.Rows.Generation.Payload {
					t.Fatalf("day %d generation %s mismatch: got workspace=%s key=%s created=%v terminal=%v",
						d, w.Rows.Generation.ID, gr.workspaceID, gr.keyHash, gr.createdAt, gr.terminalAt)
				}

				act, ok := activities[w.Rows.Activity.ID]
				if !ok {
					t.Fatalf("day %d missing tr_operational_analytics_outbox row for %s", d, w.Rows.Activity.ID)
				}
				if act.shard != w.Rows.Activity.Shard || !act.commitTS.Equal(ew.commitTS) ||
					act.kind != w.Rows.Activity.Kind || act.payload != w.Rows.Activity.Payload {
					t.Fatalf("day %d activity %s mismatch: got shard=%d commitTS=%v kind=%s, want shard=%d commitTS=%v kind=%s",
						d, w.Rows.Activity.ID, act.shard, act.commitTS, act.kind,
						w.Rows.Activity.Shard, ew.commitTS, w.Rows.Activity.Kind)
				}

				if w.Rows.Benchmark != nil {
					br, ok := benchmarks[w.Rows.Benchmark.ID]
					if !ok {
						t.Fatalf("day %d missing tr_analytics_outbox row for %s", d, w.Rows.Benchmark.ID)
					}
					if br.shard != w.Rows.Benchmark.Shard || !br.commitTS.Equal(ew.commitTS) ||
						br.payload != w.Rows.Benchmark.Payload {
						t.Fatalf("day %d benchmark %s mismatch: got shard=%d commitTS=%v, want shard=%d commitTS=%v",
							d, w.Rows.Benchmark.ID, br.shard, br.commitTS, w.Rows.Benchmark.Shard, ew.commitTS)
					}
				}
			}
			return packTerms
		}()

		// Replay one pack from two days earlier on this day.
		if d >= 2 {
			replayLate(d-2, day.at)
		}

		// Verify every key's per-shard window starts and counters, and aggregate
		// lifetime, day, week and month totals against literal expected values.
		for kIdx, hk := range keys {
			var gotLife, gotDay, gotWeek, gotMonth int64
			for shard := range hk.shards {
				ks := keyShard{hk.keyHash, shard}
				u := keyUsage(t, db, hk.keyHash, shard)
				if u[1] != 0 {
					t.Fatalf("day %d key %s shard %d byok_usage=%d, want 0", d, hk.keyHash, shard, u[1])
				}
				if u[0] != shardLifeUsage[ks] {
					t.Fatalf("day %d key %s shard %d lifetime usage=%d, want %d", d, hk.keyHash, shard, u[0], shardLifeUsage[ks])
				}
				gotLife += u[0]

				row, err := db.Single().ReadRow(ctx, "tr_key_limit", spanner.Key{hk.keyHash, shard},
					[]string{"day_start", "week_start", "month_start"})
				if err != nil {
					t.Fatalf("day %d read starts for %s shard %d: %v", d, hk.keyHash, shard, err)
				}
				var ds, ws, ms spanner.NullTime
				if err := row.Columns(&ds, &ws, &ms); err != nil {
					t.Fatal(err)
				}
				if !shardTouched[ks] {
					if ds.Valid || ws.Valid || ms.Valid || u != [5]int64{} {
						t.Fatalf("day %d untouched shard %+v has starts=(%v,%v,%v) usage=%v", d, ks, ds, ws, ms, u)
					}
					continue
				}
				wantStarts := shardStarts[ks]
				if !ds.Valid || !ds.Time.Equal(wantStarts[0]) ||
					!ws.Valid || !ws.Time.Equal(wantStarts[1]) ||
					!ms.Valid || !ms.Time.Equal(wantStarts[2]) {
					t.Fatalf("day %d key %s shard %d starts=(%v, %v, %v), want (%v, %v, %v)",
						d, hk.keyHash, shard, ds, ws, ms, wantStarts[0], wantStarts[1], wantStarts[2])
				}
				wantShardUsage := shardWindowUsage[ks]
				if u[2] != wantShardUsage[0] || u[3] != wantShardUsage[1] || u[4] != wantShardUsage[2] {
					t.Fatalf("day %d key %s shard %d window usage=(%d,%d,%d), want (%d,%d,%d)",
						d, hk.keyHash, shard, u[2], u[3], u[4], wantShardUsage[0], wantShardUsage[1], wantShardUsage[2])
				}
				if ds.Time.Equal(day.floors[0]) {
					gotDay += u[2]
				}
				if ws.Time.Equal(day.floors[1]) {
					gotWeek += u[3]
				}
				if ms.Time.Equal(day.floors[2]) {
					gotMonth += u[4]
				}
			}
			if gotLife != day.lifeTotals[kIdx] || gotDay != day.dayTotals[kIdx] ||
				gotWeek != day.weekTotals[kIdx] || gotMonth != day.monthTotals[kIdx] {
				t.Fatalf("day %d key %s usage (life, day, week, month) = (%d, %d, %d, %d), want (%d, %d, %d, %d)",
					d, hk.keyHash, gotLife, gotDay, gotWeek, gotMonth,
					day.lifeTotals[kIdx], day.dayTotals[kIdx], day.weekTotals[kIdx], day.monthTotals[kIdx])
			}
		}

		// The earliest winning pack of day d sets due_at and pending_since for
		// any follow-up row created on day d. Rows already waiting from an
		// earlier day must keep their original due_at and pending_since.
		dayFirstNow := packTerminalAt[0]
		if d%2 == 1 && packTerminalAt[2].Before(dayFirstNow) {
			dayFirstNow = packTerminalAt[2]
		}
		for _, ws := range []string{"ws-burst-1", "ws-burst-2"} {
			fk := followUpOf(ws)
			if _, seen := firstPending[fk]; !seen {
				firstPending[fk] = dayFirstNow
			}
			gen := int64((d + 1) * packsPerDay)
			latest := dayLatest[ws]
			wantFollowUps[fk] = followUp{
				generation:   gen,
				dueAt:        at(firstPending[fk]),
				pendingSince: at(firstPending[fk]),
				refill:       whole64(gen),
				model:        text(latest.model),
				provider:     text(latest.provider),
				calledAt:     at(latest.calledAt),
			}
		}
		for kIdx, hk := range keys {
			totals := [3]int64{day.dayTotals[kIdx], day.weekTotals[kIdx], day.monthTotals[kIdx]}
			for j, win := range keywindow.Windows {
				fk := followUpKey{hk.workspace, hk.keyHash, win, day.floors[j]}
				prev, existed := wantFollowUps[fk]
				if d > 0 && day.turned[j] && existed {
					t.Fatalf("day %d window %s was marked turned but key %+v already existed", d, win, fk)
				}
				if d > 0 && !day.turned[j] && !existed {
					t.Fatalf("day %d window %s was marked stayed but key %+v was missing", d, win, fk)
				}
				if !existed {
					firstPending[fk] = dayFirstNow
				}
				wantFollowUps[fk] = followUp{
					generation:   prev.generation + packsPerDay,
					dueAt:        at(firstPending[fk]),
					pendingSince: at(firstPending[fk]),
					total:        whole64(totals[j]),
				}
			}
		}

		gotChecks := checks(t, db, false)
		if !reflect.DeepEqual(gotChecks, wantFollowUps) {
			t.Fatalf("day %d follow-up rows mismatch:\ngot:  %+v\nwant: %+v", d, gotChecks, wantFollowUps)
		}

		// Verify nothing is in tr_lease_quarantine.
		if kept := readQuarantine(t, db); len(kept) != 0 {
			t.Fatalf("day %d quarantine not empty: %+v", d, kept)
		}
	}

	// Finish the late replay two days later for the final two days so every day
	// has a pack written once more two days later.
	for d := len(schedule) - 2; d < len(schedule); d++ {
		replayLate(d, schedule[d].at.AddDate(0, 0, 2))
	}

	// Hold the shared Go-to-Python fixture to the exact follow-up rows written
	// by two bursts of one hot key across Sunday 2026-11-29 and Monday
	// 2026-11-30, checking both still-waiting accumulation and post-drain
	// re-arming across the day and ISO-week turn.
	t.Run("fixture", func(t *testing.T) {
		const (
			ws     = "ws-burst-1"
			key    = "key-hot-a"
			shards = int64(4)
		)
		s, fdb := isolatedCompareStore(t)
		var fKeyMuts []*spanner.Mutation
		for shard := range shards {
			fKeyMuts = append(fKeyMuts, keyRow(key, shard, spanner.NullTime{}, map[string]any{
				"usage": int64(0), "byok_usage": int64(0),
				"day_usage": int64(0), "week_usage": int64(0), "month_usage": int64(0),
			}))
		}
		apply(t, fdb, fKeyMuts...)

		type settleSpec struct {
			name   string
			shard  int64
			charge int64
			offset time.Duration
		}
		admitAndWrite := func(dayAt time.Time, specs []settleSpec) time.Time {
			t.Helper()
			s.booksAt = func(time.Time) time.Time { return dayAt }
			var admit []spanner.Statement
			won := make([]WonSettle, len(specs))
			for i, sp := range specs {
				ps, w, _ := makeBurstSettle(t, base, sp.name, ws, key, sp.shard, sp.charge, dayAt.Add(sp.offset))
				for _, stmt := range ps.Authorize {
					admit = append(admit, stmt.with(t, nil))
				}
				won[i] = w
			}
			admit = append(admit, spanner.Statement{
				SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE lease_mark IS NULL`,
			})
			run(t, fdb, admit...)
			got := writeSettles(t, s, won...)
			want := results(slices.Repeat([]SettleDone{SettleWritten}, len(won))...)
			if !slices.Equal(got.Winners, want) || got.Missed != nil {
				t.Fatalf("fixture batch %s: got %+v, want all written", specs[0].name, got)
			}
			row, err := fdb.Single().ReadRow(context.Background(), "tr_generation",
				spanner.Key{won[0].Rows.Generation.ID}, []string{"terminal_at"})
			if err != nil {
				t.Fatal(err)
			}
			var terminalAt time.Time
			if err := row.Columns(&terminalAt); err != nil {
				t.Fatal(err)
			}
			return terminalAt.UTC()
		}

		day1At := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
		day1Floor := utcDay(2026, 11, 29)
		week1Floor := utcDay(2026, 11, 23)
		month1Floor := utcDay(2026, 11, 1)

		b1Pack0Now := admitAndWrite(day1At, []settleSpec{
			{name: "fx-d1-p0-s0", shard: 0, charge: 250, offset: 0},
			{name: "fx-d1-p0-s1", shard: 1, charge: 350, offset: time.Second},
		})
		wantB1P0 := map[followUpKey]followUp{
			followUpOf(ws): {
				generation: 1, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now),
				refill: whole64(1), model: text("fixture-lab/model-v1"), provider: text("fixture-provider"),
				calledAt: at(day1At.Add(time.Second)),
			},
			{ws, key, keywindow.Daily, day1Floor}:     {generation: 1, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(600)},
			{ws, key, keywindow.Weekly, week1Floor}:   {generation: 1, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(600)},
			{ws, key, keywindow.Monthly, month1Floor}: {generation: 1, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(600)},
		}
		if got := checks(t, fdb, false); !reflect.DeepEqual(got, wantB1P0) {
			t.Fatalf("burst 1 pack 0 follow-ups mismatch:\ngot:  %+v\nwant: %+v", got, wantB1P0)
		}

		// Second pack lands while burst 1's rows are still waiting.
		admitAndWrite(day1At, []settleSpec{
			{name: "fx-d1-p1-s0", shard: 2, charge: 400, offset: 2 * time.Second},
			{name: "fx-d1-p1-s1", shard: 3, charge: 500, offset: 3 * time.Second},
		})
		wantB1 := map[followUpKey]followUp{
			followUpOf(ws): {
				generation: 2, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now),
				refill: whole64(2), model: text("fixture-lab/model-v1"), provider: text("fixture-provider"),
				calledAt: at(day1At.Add(3 * time.Second)),
			},
			{ws, key, keywindow.Daily, day1Floor}:     {generation: 2, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(1500)},
			{ws, key, keywindow.Weekly, week1Floor}:   {generation: 2, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(1500)},
			{ws, key, keywindow.Monthly, month1Floor}: {generation: 2, dueAt: at(b1Pack0Now), pendingSince: at(b1Pack0Now), total: whole64(1500)},
		}
		gotB1 := checks(t, fdb, false)
		if !reflect.DeepEqual(gotB1, wantB1) {
			t.Fatalf("burst 1 follow-ups mismatch:\ngot:  %+v\nwant: %+v", gotB1, wantB1)
		}
		b1FixtureRows := serializeBurstFollowUpRows(t, gotB1, b1Pack0Now, day1At)

		// Clear the work columns as Python's finish leaves them after draining burst 1.
		run(t, fdb, spanner.Statement{
			SQL: `UPDATE tr_settle_followup
			         SET due_at = NULL, pending_since = NULL, claim_id = NULL,
			             claimed_until = NULL, refill_generation = NULL, called_at = NULL
			       WHERE workspace_id = @ws`,
			Params: map[string]any{"ws": ws},
		})

		// Day 2 crosses into Monday 2026-11-30: day and ISO week turn, month stays.
		// Only shards 0 and 1 receive charges so shards 2 and 3 remain stale.
		day2At := time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC)
		day2Floor := utcDay(2026, 11, 30)
		week2Floor := utcDay(2026, 11, 30)

		b2Pack0Now := admitAndWrite(day2At, []settleSpec{
			{name: "fx-d2-p0-s0", shard: 0, charge: 300, offset: 0},
			{name: "fx-d2-p0-s1", shard: 1, charge: 400, offset: time.Second},
		})
		admitAndWrite(day2At, []settleSpec{
			{name: "fx-d2-p1-s0", shard: 0, charge: 450, offset: 2 * time.Second},
			{name: "fx-d2-p1-s1", shard: 1, charge: 550, offset: 3 * time.Second},
		})
		wantB2All := map[followUpKey]followUp{
			followUpOf(ws): {
				generation: 4, dueAt: at(b2Pack0Now), pendingSince: at(b2Pack0Now),
				refill: whole64(4), model: text("fixture-lab/model-v1"), provider: text("fixture-provider"),
				calledAt: at(day2At.Add(3 * time.Second)),
			},
			{ws, key, keywindow.Daily, day1Floor}:     {generation: 2, total: whole64(1500)},
			{ws, key, keywindow.Weekly, week1Floor}:   {generation: 2, total: whole64(1500)},
			{ws, key, keywindow.Daily, day2Floor}:     {generation: 2, dueAt: at(b2Pack0Now), pendingSince: at(b2Pack0Now), total: whole64(1700)},
			{ws, key, keywindow.Weekly, week2Floor}:   {generation: 2, dueAt: at(b2Pack0Now), pendingSince: at(b2Pack0Now), total: whole64(1700)},
			{ws, key, keywindow.Monthly, month1Floor}: {generation: 4, dueAt: at(b2Pack0Now), pendingSince: at(b2Pack0Now), total: whole64(3200)},
		}
		gotB2 := checks(t, fdb, false)
		if !reflect.DeepEqual(gotB2, wantB2All) {
			t.Fatalf("burst 2 follow-ups mismatch:\ngot:  %+v\nwant: %+v", gotB2, wantB2All)
		}
		b2FixtureRows := serializeBurstFollowUpRows(t, gotB2, b2Pack0Now, day2At)

		doc := burstFollowUpFixture{
			Version:     1,
			Generator:   "go test ./internal/store -run TestBurstsOnSharedHotKeysAcrossTurnedDays -update",
			Description: "Follow-up rows written by Store.WriteSettles for two bursts of one multi-shard hot key across Sunday 2026-11-29 and Monday 2026-11-30.",
			WorkspaceID: ws,
			KeyHash:     key,
			Bursts: []burstFollowUpFixtureSet{
				{Name: "day_1_sunday", At: day1At.Format(time.RFC3339), Rows: b1FixtureRows},
				{Name: "day_2_monday", At: day2At.Format(time.RFC3339), Rows: b2FixtureRows},
			},
		}
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		enc.SetIndent("", "  ")
		if err := enc.Encode(doc); err != nil {
			t.Fatal(err)
		}
		made := buf.Bytes()

		path := filepath.Join("..", "..", "testdata", "burst_settle_followups_v1.json")
		if *updateBurstFollowups {
			if err := os.WriteFile(path, made, 0o644); err != nil {
				t.Fatal(err)
			}
		}
		onDisk, err := os.ReadFile(path)
		if err != nil || !bytes.Equal(onDisk, made) {
			t.Fatalf("%s is stale (%v); run this test with -update", path, err)
		}
	})
}
