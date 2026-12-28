package store

import (
	"context"
	"fmt"
	"maps"
	"reflect"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

func text(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
func at(t time.Time) spanner.NullTime  { return spanner.NullTime{Time: t, Valid: true} }
func whole64(n int64) spanner.NullInt64 {
	return spanner.NullInt64{Int64: n, Valid: true}
}

// What a row says once a batch has asked for its checks.
func TestFollowUpWithWhatABatchAsks(t *testing.T) {
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	before, later := now.Add(-time.Minute), now.Add(time.Minute)
	charged := asked{charged: true, model: text("m2"), provider: text("p2"), calledAt: at(now)}
	free := charged
	free.charged = false
	for _, tc := range []struct {
		name string
		f    followUp
		a    asked
		want followUp
	}{
		{"none", followUp{}, charged, followUp{generation: 1, dueAt: at(now), pendingSince: at(now), refill: whole64(1),
			model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"none, at no cost", followUp{}, free, followUp{generation: 1, dueAt: at(now), pendingSince: at(now),
			model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"finished", followUp{generation: 7, model: text("m1"), provider: text("p1")}, charged,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(now), refill: whole64(8), model: text("m2"),
				provider: text("p2"), calledAt: at(now)}},
		{"a refill still to check, and one at no cost", followUp{generation: 7, dueAt: at(before), pendingSince: at(before),
			refill: whole64(6), calledAt: at(before)}, free,
			followUp{generation: 8, dueAt: at(before), pendingSince: at(before), refill: whole64(6), model: text("m2"),
				provider: text("p2"), calledAt: at(now)}},
		{"put off", followUp{generation: 7, dueAt: at(later), pendingSince: at(before), refill: whole64(7),
			calledAt: at(before)}, charged,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(before), refill: whole64(8), model: text("m2"),
				provider: text("p2"), calledAt: at(now)}},
		{"a worker has it", followUp{generation: 7, dueAt: at(before), pendingSince: at(before), claimID: text("c"),
			claimedUntil: at(later), refill: whole64(7), calledAt: at(before)}, charged,
			followUp{generation: 8, dueAt: at(before), pendingSince: at(before), claimID: text("c"), claimedUntil: at(later),
				refill: whole64(8), model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"its settle was later", followUp{generation: 7, model: text("m1"), provider: text("p1"), calledAt: at(later)}, charged,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(now), refill: whole64(8), model: text("m1"),
				provider: text("p1"), calledAt: at(later)}},
		{"a key's first", followUp{}, asked{total: whole64(9)},
			followUp{generation: 1, dueAt: at(now), pendingSince: at(now), total: whole64(9)}},
		{"a key's", followUp{generation: 7, total: whole64(5)}, asked{total: whole64(11)},
			followUp{generation: 8, dueAt: at(now), pendingSince: at(now), total: whole64(11)}},
		{"a key's whose counter was turned back", followUp{generation: 7, dueAt: at(before), pendingSince: at(before), total: whole64(11)},
			asked{total: whole64(1)},
			followUp{generation: 8, dueAt: at(before), pendingSince: at(before), total: whole64(11)}},
	} {
		if got := tc.f.with(tc.a, now); got != tc.want {
			t.Errorf("%s: %+v, want %+v", tc.name, got, tc.want)
		}
	}
	if got := cut(strings.Repeat("é", 201), 200); got != text(strings.Repeat("é", 200)) {
		t.Errorf("cut to %d bytes", len(got.StringVal))
	}
}

// checks are the rows of tr_settle_followup. With untimed, each is to be due
// since it was asked for, and is given without the two times.
func checks(t *testing.T, db *spanner.Client, untimed bool) map[followUpKey]followUp {
	t.Helper()
	out := map[followUpKey]followUp{}
	if err := db.Single().Read(context.Background(), "tr_settle_followup", spanner.AllKeys(), followUpColumns).Do(func(row *spanner.Row) error {
		k, f, err := readFollowUp(row)
		if err != nil {
			return err
		}
		f.calledAt.Time = f.calledAt.Time.UTC()
		if untimed {
			if !f.dueAt.Valid || f.pendingSince != f.dueAt {
				t.Errorf("%+v is due at %v, pending since %v", k, f.dueAt, f.pendingSince)
			}
			f.dueAt, f.pendingSince = spanner.NullTime{}, spanner.NullTime{}
		}
		out[k] = f
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return out
}

// A batch asks for one check of its workspace, which names its latest settle,
// and one of its key for each window, with what the key has used there on all
// its shards. A second batch asks for them again in the same rows, and the first
// sent again asks for nothing.
func TestWriteSettlesAsksForItsChecks(t *testing.T) {
	settles := pythonSettles(t)[:4]
	s, db := settleDB(t, settles)
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	s.booksAt = func(time.Time) time.Time { return now }
	day, week, month := keywindow.Floors(now)
	apply(t, db, keyRow("key-vec-1", 0, at(now), map[string]any{"day_start": day, "week_start": week, "month_start": month}),
		// Another shard, whose day is an older one, and whose month is no one's yet.
		keyRow("key-vec-1", 3, at(now), map[string]any{"day_start": day.AddDate(0, 0, -1), "week_start": week,
			"month_start": spanner.NullTime{}}),
		// And a key that the batch has nothing of.
		keyRow("key-other", 0, at(now), nil))
	won := make([]WonSettle, len(settles))
	latest := 1
	for i, p := range settles {
		won[i] = p.won(t)
		won[i].Rows.Generation.CreatedAt = now.Add(time.Duration(-i) * time.Second)
		won[i].Rows.Model = fmt.Sprintf("model-%d", i)
	}
	won[0].Rows.Generation.CreatedAt = now.Add(-time.Hour)
	want := func(generation int64, w WonSettle, charged int64) map[followUpKey]followUp {
		ws := w.Ref.Workspace
		return map[followUpKey]followUp{
			followUpOf(ws): {generation: generation, refill: whole64(generation), model: text(w.Rows.Model),
				provider: text(w.Rows.Provider), calledAt: at(w.Rows.Generation.CreatedAt)},
			{ws, "key-vec-1", keywindow.Daily, day}:     {generation: generation, total: whole64(10 + charged)},
			{ws, "key-vec-1", keywindow.Weekly, week}:   {generation: generation, total: whole64(20 + 20 + charged)},
			{ws, "key-vec-1", keywindow.Monthly, month}: {generation: generation, total: whole64(30 + charged)},
		}
	}
	first := won[0].Winner.Charge + won[1].Winner.Charge + won[2].Winner.Charge
	if first == 0 || won[3].Winner.Charge == 0 {
		t.Fatal("the settles charge nothing")
	}
	writeSettles(t, s, won[:3]...)
	if got := checks(t, db, true); !reflect.DeepEqual(got, want(1, won[latest], first)) {
		t.Errorf("%+v\nwant %+v", got, want(1, won[latest], first))
	}
	before := whole(t, db)
	writeSettles(t, s, won[:3]...)
	same(t, whole(t, db), before)

	// One whose request was made earlier than the latest so far.
	writeSettles(t, s, won[3])
	if got, want := checks(t, db, true), want(2, won[latest], first+won[3].Winner.Charge); !reflect.DeepEqual(got, want) {
		t.Errorf("%+v\nwant %+v", got, want)
	}
}

// Each key of a batch is told of its own use, over all of its shards.
func TestWriteSettlesTellsEachKeyItsOwnTotal(t *testing.T) {
	settles := pythonSettles(t)[:3]
	s, db := settleDB(t, settles)
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	s.booksAt = func(time.Time) time.Time { return now }
	day, week, month := keywindow.Floors(now)
	starts := map[string]any{"day_start": day, "week_start": week, "month_start": month}
	won := make([]WonSettle, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
		key := fmt.Sprintf("key-%d", i/2)
		won[i].Rows.KeyHash, won[i].Rows.Shard = key, int64(i%2)
		apply(t, db, keyRow(key, int64(i%2), at(now), starts))
		rewrite(t, db, won[i].Row, map[string]any{"key_hash": key})
	}
	writeSettles(t, s, won...)
	got, ws := checks(t, db, true), won[0].Ref.Workspace
	for key, want := range map[string]int64{"key-0": 20 + won[0].Winner.Charge + won[1].Winner.Charge, "key-1": 10 + won[2].Winner.Charge} {
		if f := got[followUpKey{ws, key, keywindow.Daily, day}]; f.total != whole64(want) {
			t.Errorf("%s has used %v today, want %d", key, f.total, want)
		}
	}
	if len(got) != 7 {
		t.Errorf("%d rows: %+v", len(got), got)
	}
}

// Batches on both sides of a daily, weekly, or monthly turn leave a row for
// each instance of every window that turned, keep one shared row for every
// window that stayed, turn stale key counters without summing old usage, and
// send late-clock bookings to the new window once a shard has turned.
func TestWriteSettlesAsksForEachWindowItBooksIn(t *testing.T) {
	for _, tc := range []struct {
		name      string
		turn      time.Time
		oldFloors [3]time.Time
		newFloors [3]time.Time
		turned    [3]bool
	}{
		// Wednesday to Thursday: only the day turns.
		{
			name:      "day",
			turn:      utcDay(2026, 12, 17),
			oldFloors: [3]time.Time{utcDay(2026, 12, 16), utcDay(2026, 12, 14), utcDay(2026, 12, 1)},
			newFloors: [3]time.Time{utcDay(2026, 12, 17), utcDay(2026, 12, 14), utcDay(2026, 12, 1)},
			turned:    [3]bool{true, false, false},
		},
		// Sunday to Monday mid-month: the day and the week turn; the month stays.
		{
			name:      "week",
			turn:      utcDay(2026, 12, 21),
			oldFloors: [3]time.Time{utcDay(2026, 12, 20), utcDay(2026, 12, 14), utcDay(2026, 12, 1)},
			newFloors: [3]time.Time{utcDay(2026, 12, 21), utcDay(2026, 12, 21), utcDay(2026, 12, 1)},
			turned:    [3]bool{true, true, false},
		},
		// Monday Nov 30 to Tuesday Dec 1: the day and the month turn; the week stays.
		{
			name:      "month",
			turn:      utcDay(2026, 12, 1),
			oldFloors: [3]time.Time{utcDay(2026, 11, 30), utcDay(2026, 11, 30), utcDay(2026, 11, 1)},
			newFloors: [3]time.Time{utcDay(2026, 12, 1), utcDay(2026, 11, 30), utcDay(2026, 12, 1)},
			turned:    [3]bool{true, false, true},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			settles := pythonSettles(t)[:3]
			s, db := settleDB(t, settles)
			oldFloors := tc.oldFloors
			newFloors := tc.newFloors
			apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil), keyRow("key-vec-1", 1, spanner.NullTime{}, nil))
			won := []WonSettle{settles[0].won(t), settles[1].won(t), settles[2].won(t)}
			won[0].Rows.Shard, won[1].Rows.Shard, won[2].Rows.Shard = 0, 1, 0
			for i, w := range won {
				if !w.Rows.Generation.CreatedAt.Before(tc.turn) {
					t.Fatalf("settle %d was admitted at %v, not before %v", i, w.Rows.Generation.CreatedAt, tc.turn)
				}
			}
			charge := []int64{won[0].Winner.Charge, won[1].Winner.Charge, won[2].Winner.Charge}
			s.booksAt = func(time.Time) time.Time { return tc.turn.Add(-time.Second) }
			writeSettles(t, s, won[:2]...)
			s.booksAt = func(time.Time) time.Time { return tc.turn }
			writeSettles(t, s, won[2])

			// Shard 0 turned its stale window counters without summing old usage;
			// shard 1 kept its old window counters untouched.
			for shard, wantStarts := range map[int64][3]time.Time{0: newFloors, 1: oldFloors} {
				row, err := db.Single().ReadRow(context.Background(), "tr_key_limit", spanner.Key{"key-vec-1", shard},
					[]string{"day_start", "week_start", "month_start"})
				if err != nil {
					t.Fatal(err)
				}
				var starts [3]time.Time
				if err := row.Columns(&starts[0], &starts[1], &starts[2]); err != nil {
					t.Fatal(err)
				}
				if starts != wantStarts {
					t.Errorf("shard %d starts %v, want %v", shard, starts, wantStarts)
				}
				usage := keyUsage(t, db, "key-vec-1", shard)
				for i := range 3 {
					var want int64
					switch {
					case shard == 1:
						want = charge[1]
					case tc.turned[i]:
						want = charge[2]
					default:
						want = charge[0] + charge[2]
					}
					if usage[2+i] != want {
						t.Errorf("shard %d %s usage is %d, want %d", shard, keywindow.Windows[i], usage[2+i], want)
					}
				}
			}

			ws := won[0].Ref.Workspace
			got := checks(t, db, false)
			wantChecks := map[followUpKey]int64{}
			for i, w := range keywindow.Windows {
				if tc.turned[i] {
					wantChecks[followUpKey{ws, "key-vec-1", w, oldFloors[i]}] = charge[0] + charge[1]
					wantChecks[followUpKey{ws, "key-vec-1", w, newFloors[i]}] = charge[2]
				} else {
					wantChecks[followUpKey{ws, "key-vec-1", w, newFloors[i]}] = charge[0] + charge[1] + charge[2]
				}
			}
			for k, want := range wantChecks {
				if got[k].total != whole64(want) {
					t.Errorf("%s from %v: %v, want %d", k.window, k.start, got[k].total, want)
				}
			}
			if len(got) != 1+len(wantChecks) {
				t.Errorf("%d rows: %+v", len(got), got)
			}

			// Two more that are booked late, by a node whose time was read before
			// the turn, on each of the key's shards: the one that has turned to the
			// next window, and the one that has not. The window that ended is not
			// whole any more, so both go to the next.
			total := charge[2]
			for shard := range 2 {
				more := pythonSettles(t)[0].as(t, fmt.Sprintf("late-%d", shard))
				run(t, db, more.Authorize[0].with(t, nil), more.Authorize[1].with(t, nil), spanner.Statement{
					SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE lease_mark IS NULL`})
				late := more.won(t)
				late.Rows.Shard = int64(shard)
				before := checks(t, db, false)
				s.booksAt = func(time.Time) time.Time { return tc.turn.Add(-time.Second) }
				writeSettles(t, s, late)
				got = checks(t, db, false)
				total += late.Winner.Charge
				for i, w := range keywindow.Windows {
					if !tc.turned[i] {
						continue
					}
					oldKey := followUpKey{ws, "key-vec-1", w, oldFloors[i]}
					if got[oldKey] != before[oldKey] {
						t.Errorf("shard %d: old %s: %+v, was %+v", shard, w, got[oldKey], before[oldKey])
					}
					newKey := followUpKey{ws, "key-vec-1", w, newFloors[i]}
					if next := got[newKey]; next.generation != int64(shard+2) || next.total != whole64(total) {
						t.Errorf("shard %d: new %s: %+v, want generation %d total %d", shard, w, next, shard+2, total)
					}
				}
			}
		})
	}
}

// A key's usage goes to the windows of the time, or to those that a row of its own
// has just turned to, and to no others: not another key's, nor those of a clock
// that is far ahead.
func TestUsageIsBookedInNoWindowThatARowHasLeft(t *testing.T) {
	midnight := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	day, week, month := keywindow.Floors(midnight.Add(-1))
	row := func(day, week, month time.Time) keyCounter {
		return keyCounter{start: [3]spanner.NullTime{at(day), at(week), at(month)}}
	}
	old, new := row(day, week, month), map[string]time.Time{"key": midnight}
	for _, tc := range []struct {
		name   string
		before time.Duration
		rows   map[keyShard]keyCounter
		want   map[string]time.Time
	}{
		{"none", 1, nil, nil},
		{"not turned", 1, map[keyShard]keyCounter{{"key", 0}: old, {"key", 1}: {}}, nil},
		{"at the turn", 0, map[keyShard]keyCounter{{"key", 0}: row(midnight, week, midnight)}, nil},
		{"one turned", 1, map[keyShard]keyCounter{{"key", 0}: old, {"key", 1}: row(midnight, week, midnight)}, new},
		{"only its month turned", 1, map[keyShard]keyCounter{{"key", 0}: row(day, week, midnight), {"key", 1}: old}, new},
		{"another key's", 1, map[keyShard]keyCounter{{"key", 0}: old, {"other", 0}: row(midnight, week, midnight)},
			map[string]time.Time{"other": midnight}},
		{"far ahead", clocksApart, map[keyShard]keyCounter{{"key", 0}: row(midnight, week, midnight)}, nil},
		{"just short of that", clocksApart - 1, map[keyShard]keyCounter{{"key", 0}: row(midnight, week, midnight)}, new},
		// The new year is a Friday, and a week begins on no other day than a Monday.
		{"not where its window begins", 1, map[keyShard]keyCounter{{"key", 0}: row(day, midnight, month),
			{"key", 1}: row(midnight.Add(1), week, midnight.Add(time.Microsecond)), {"key", 2}: row(midnight.Add(time.Second), week, month)}, nil},
		{"beside one that is", 1, map[keyShard]keyCounter{{"key", 0}: row(midnight.Add(1), midnight, midnight)}, new},
	} {
		if got := turned(midnight.Add(-tc.before), tc.rows); !maps.Equal(got, tc.want) {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
}

// What a key has used in a window is all that its rows have in it, also a row whose
// start is not where the window begins: the row of its usage is one, and its total is
// what the key's limit is held to.
func TestAKeysUsageIsSummedByWindow(t *testing.T) {
	at := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	day, week, month := keywindow.Floors(at)
	counter := func(day, week, month time.Time, usage int64) keyCounter {
		c := keyCounter{start: [3]spanner.NullTime{{Time: day, Valid: true}, {Time: week, Valid: true}, {Time: month, Valid: true}}}
		for i := range c.usage {
			c.usage[i] = spanner.NullInt64{Int64: usage, Valid: true}
		}
		return c
	}
	first, second := keyShard{"key", 0}, keyShard{"key", 1}
	before := map[keyShard]keyCounter{first: counter(day, week, month, 10), second: counter(at, at, at, 100)}
	after := maps.Clone(before)
	after[first] = counter(day, week, month, 13)
	want := map[keywindow.Window]windowUsage{}
	for i, start := range []time.Time{day, week, month} {
		w := keywindow.Windows[i]
		want[w] = windowUsage{"key", w, start, 3, 113}
	}
	got := map[keywindow.Window]windowUsage{}
	for _, u := range usageIn(before, after) {
		if _, twice := got[u.window]; twice {
			t.Errorf("the %s window twice", u.window)
		}
		got[u.window] = u
	}
	if !maps.Equal(got, want) {
		t.Errorf("%+v, want %+v", got, want)
	}
}

// One settle of a batch that charged asks for the refill check of them all,
// whichever comes last. The row keeps as much of a name as its column takes.
func TestWriteSettlesAsksForARefillIfOneSettleCharged(t *testing.T) {
	for free := range 2 {
		settles := pythonSettles(t)[:2]
		s, db := settleDB(t, settles)
		won := []WonSettle{settles[0].won(t), settles[1].won(t)}
		won[free].Winner.Charge = 0
		for i := range won {
			won[i].Rows.Model, won[i].Rows.Provider = strings.Repeat("é", 300), strings.Repeat("é", 300)
		}
		writeSettles(t, s, won...)
		if got := checks(t, db, true)[followUpOf(won[0].Ref.Workspace)]; got.generation != 1 || got.refill != whole64(1) ||
			got.model != text(strings.Repeat("é", 200)) || got.provider != text(strings.Repeat("é", 100)) {
			t.Errorf("settle %d at no cost: %+v", free, got)
		}
	}
}

// A settle that charged nothing asks for its workspace's milestone alone. One
// whose usage no counter took, or only one that no window has, asks for no
// check of its key.
func TestWriteSettlesAsksForNoCheckItsSettlesDoNotCallFor(t *testing.T) {
	settles := pythonSettles(t)[:3]
	s, db := settleDB(t, settles)
	free, unbooked, own := settles[0].won(t), settles[1].won(t), settles[2].won(t)
	free.Winner.Charge = 0
	of := followUpOf(free.Ref.Workspace)
	writeSettles(t, s, free)
	if got := checks(t, db, true); len(got) != 1 || got[of].generation != 1 || got[of].refill.Valid ||
		got[of].calledAt.Time.IsZero() || !got[of].calledAt.Time.Equal(free.Rows.Generation.CreatedAt) ||
		got[of].model != text(free.Rows.Model) || got[of].provider != text(free.Rows.Provider) {
		t.Errorf("at no cost: %+v", got)
	}
	if got := writeSettles(t, s, unbooked); got.Winners[0].Reason != QuarantineUnbooked {
		t.Fatalf("%+v", got)
	}
	if got := checks(t, db, true); len(got) != 1 || got[of].generation != 2 || got[of].refill != whole64(2) {
		t.Errorf("booked on no key: %+v", got)
	}
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, map[string]any{"include_byok": false}))
	own.Rows.UsageType, own.Rows.Shard = "BYOK", 0
	writeSettles(t, s, own)
	if got := checks(t, db, true); len(got) != 1 || got[of].generation != 3 {
		t.Errorf("of the workspace's own key, which the budget leaves out: %+v", got)
	}
}

// A batch leaves a worker its claim, and asks for nothing more of a window
// instance whose owner was told.
func TestWriteSettlesKeepsWhatAWorkerWrote(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	s.booksAt = func(time.Time) time.Time { return now }
	day, week, _ := keywindow.Floors(now)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	first, second := settles[0].won(t), settles[1].won(t)
	first.Rows.Shard, second.Rows.Shard = 0, 0
	writeSettles(t, s, first)
	ws, until := first.Ref.Workspace, time.Date(2126, 1, 1, 0, 0, 0, 0, time.UTC)
	before := checks(t, db, false)
	row := func(k followUpKey, says map[string]any) *spanner.Mutation {
		says["workspace_id"], says["key_hash"], says["spend_window"], says["window_start"] = k.workspace, k.keyHash, string(k.window), k.start
		return spanner.UpdateMap("tr_settle_followup", says)
	}
	told := followUpKey{ws, "key-vec-1", keywindow.Daily, day}
	apply(t, db, row(followUpOf(ws), map[string]any{"claim_id": "a worker's", "claimed_until": until}),
		row(told, map[string]any{"alerted": true, "due_at": nil, "pending_since": nil}))
	writeSettles(t, s, second)
	got := checks(t, db, false)
	if f := got[followUpOf(ws)]; f.generation != 2 || f.claimID != text("a worker's") || !f.claimedUntil.Time.Equal(until) ||
		f.dueAt != before[followUpOf(ws)].dueAt {
		t.Errorf("a claimed row: %+v, was %+v", f, before[followUpOf(ws)])
	}
	if f := got[told]; f.generation != 1 || f.dueAt.Valid || !f.alerted || f.total != before[told].total {
		t.Errorf("one that was told of: %+v", f)
	}
	if f := got[followUpKey{ws, "key-vec-1", keywindow.Weekly, week}]; f.generation != 2 ||
		f.total != whole64(first.Winner.Charge+second.Winner.Charge) {
		t.Errorf("its week: %+v", f)
	}
}

// Two batches at once, each with a shard of one key: the later to commit reads
// what the other booked, so that the two do not both miss a budget that only
// their sum is over.
func TestWriteSettlesOfOneKeyAtOnceSeeEachOther(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil), keyRow("key-vec-1", 1, spanner.NullTime{}, nil))
	won := []WonSettle{settles[0].won(t), settles[1].won(t)}
	won[0].Rows.Shard, won[1].Rows.Shard = 0, 1
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	tries := 0
	s.booksAt = func(time.Time) time.Time {
		if tries++; tries == 1 {
			other, err := New(db, testConfig())
			if err != nil {
				t.Fatal(err)
			}
			other.booksAt = func(time.Time) time.Time { return now }
			writeSettles(t, other, won[1])
		}
		return now
	}
	writeSettles(t, s, won[0])
	got := checks(t, db, false)
	for k, f := range got {
		if f.generation != 2 || k.keyHash != "" && f.total != whole64(won[0].Winner.Charge+won[1].Winner.Charge) {
			t.Errorf("%+v: %+v", k, f)
		}
	}
	// Spanner may have it tried once more, for a reason of its own.
	if len(got) != 4 || tries < 2 {
		t.Errorf("%d rows after %d tries", len(got), tries)
	}
}
