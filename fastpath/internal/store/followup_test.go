package store

import (
	"context"
	"fmt"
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

// What a batch asks for on top of what a row says.
func TestFollowUpAfter(t *testing.T) {
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	before, later := now.Add(-time.Minute), now.Add(time.Minute)
	asked := followUp{model: text("m2"), provider: text("p2"), calledAt: at(now)}
	for _, tc := range []struct {
		name        string
		f, ask, now followUp
	}{
		{"none", followUp{}, asked,
			followUp{generation: 1, dueAt: at(now), pendingSince: at(now), model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"a workspace's, finished", followUp{generation: 7, model: text("m1"), provider: text("p1"), calledAt: at(before)}, asked,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(now), model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"waiting longer", followUp{generation: 7, dueAt: at(before), pendingSince: at(before), calledAt: at(before)}, asked,
			followUp{generation: 8, dueAt: at(before), pendingSince: at(before), model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"put off", followUp{generation: 7, dueAt: at(later), pendingSince: at(before), attempts: 3, calledAt: at(before)}, asked,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(before), model: text("m2"), provider: text("p2"), calledAt: at(now)}},
		{"a worker has it", followUp{generation: 7, dueAt: at(later), pendingSince: at(before), claimID: text("c"), attempts: 3,
			calledAt: at(before)}, asked,
			followUp{generation: 8, dueAt: at(later), pendingSince: at(before), claimID: text("c"), attempts: 3, model: text("m2"),
				provider: text("p2"), calledAt: at(now)}},
		{"its settle was later", followUp{generation: 7, model: text("m1"), provider: text("p1"), calledAt: at(later)}, asked,
			followUp{generation: 8, dueAt: at(now), pendingSince: at(now), model: text("m1"), provider: text("p1"), calledAt: at(later)}},
		{"a key's", followUp{generation: 7, dueAt: at(before), pendingSince: at(before), total: whole64(5)}, followUp{total: whole64(9)},
			followUp{generation: 8, dueAt: at(before), pendingSince: at(before), total: whole64(9)}},
		{"a key's whose other shards have turned", followUp{generation: 7, dueAt: at(before), pendingSince: at(before), total: whole64(9)},
			followUp{total: whole64(5)}, followUp{generation: 8, dueAt: at(before), pendingSince: at(before), total: whole64(9)}},
	} {
		if got := tc.f.after(tc.ask, now); got != tc.now {
			t.Errorf("%s: %+v, want %+v", tc.name, got, tc.now)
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
		var k followUpKey
		var window string
		var f followUp
		if err := row.Columns(&k.workspace, &k.keyHash, &window, &k.start, &f.generation, &f.dueAt, &f.pendingSince, &f.claimID,
			&f.attempts, &f.model, &f.provider, &f.calledAt, &f.total); err != nil {
			return err
		}
		k.window, k.start, f.calledAt.Time = keywindow.Window(window), k.start.UTC(), f.calledAt.Time.UTC()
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
			followUpOf(ws): {generation: generation, model: text(w.Rows.Model), provider: text(w.Rows.Provider),
				calledAt: at(w.Rows.Generation.CreatedAt)},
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
		apply(t, db, keyRow(key, int64(i%2), at(now), starts),
			spanner.UpdateMap("tr_gateway_authorization", map[string]any{"authorization_id": won[i].Row, "key_hash": key}))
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

// Batches on both sides of midnight leave a row for each day, and one for the
// week and the month they share.
func TestWriteSettlesAsksForEachWindowItBooksIn(t *testing.T) {
	settles := pythonSettles(t)[:3]
	s, db := settleDB(t, settles)
	// A Wednesday, and no month's last day.
	midnight := time.Date(2026, 12, 17, 0, 0, 0, 0, time.UTC)
	_, week, month := keywindow.Floors(midnight)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil), keyRow("key-vec-1", 1, spanner.NullTime{}, nil))
	won := []WonSettle{settles[0].won(t), settles[1].won(t), settles[2].won(t)}
	won[0].Rows.Shard, won[1].Rows.Shard, won[2].Rows.Shard = 0, 1, 0
	charge := []int64{won[0].Winner.Charge, won[1].Winner.Charge, won[2].Winner.Charge}
	s.booksAt = func(time.Time) time.Time { return midnight.Add(-time.Second) }
	writeSettles(t, s, won[:2]...)
	s.booksAt = func(time.Time) time.Time { return midnight }
	writeSettles(t, s, won[2])
	ws := won[0].Ref.Workspace
	got := checks(t, db, false)
	for k, want := range map[followUpKey]int64{
		{ws, "key-vec-1", keywindow.Daily, midnight.AddDate(0, 0, -1)}: charge[0] + charge[1],
		{ws, "key-vec-1", keywindow.Daily, midnight}:                   charge[2],
		{ws, "key-vec-1", keywindow.Weekly, week}:                      charge[0] + charge[1] + charge[2],
		{ws, "key-vec-1", keywindow.Monthly, month}:                    charge[0] + charge[1] + charge[2],
	} {
		if got[k].total != whole64(want) {
			t.Errorf("%s from %v: %v, want %d", k.window, k.start, got[k].total, want)
		}
	}
	if len(got) != 5 {
		t.Errorf("%d rows: %+v", len(got), got)
	}

	// One more that is booked late, by a node whose time was read before
	// midnight, goes to the day its shard has turned to, and asks for that one.
	more := pythonSettles(t)[0].as(t, "late")
	run(t, db, more.Authorize[0].with(t, nil), more.Authorize[1].with(t, nil), spanner.Statement{
		SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE lease_mark IS NULL`})
	late := more.won(t)
	late.Rows.Shard = 0
	s.booksAt = func(time.Time) time.Time { return midnight.Add(-time.Second) }
	writeSettles(t, s, late)
	got = checks(t, db, false)
	for start, want := range map[time.Time]followUp{
		midnight.AddDate(0, 0, -1): {generation: 1, total: whole64(charge[0] + charge[1])},
		midnight:                   {generation: 2, total: whole64(charge[2] + late.Winner.Charge)},
	} {
		f := got[followUpKey{ws, "key-vec-1", keywindow.Daily, start}]
		if f.generation != want.generation || f.total != want.total {
			t.Errorf("the day from %v: %+v, want %+v", start, f, want)
		}
	}
}

// A settle that charged nothing asks for its workspace's check alone, and so
// does one whose usage no counter took. A row that a worker has stays its own.
func TestWriteSettlesAsksForNoCheckOfAKeyItBooksNothingOn(t *testing.T) {
	settles := pythonSettles(t)[:3]
	s, db := settleDB(t, settles)
	free, unbooked, charged := settles[0].won(t), settles[1].won(t), settles[2].won(t)
	free.Winner.Charge = 0
	ws := free.Ref.Workspace
	if got := writeSettles(t, s, free, unbooked); got.Winners[1].Reason != QuarantineUnbooked {
		t.Fatalf("%+v", got)
	}
	got := checks(t, db, true)
	if len(got) != 1 || got[followUpOf(ws)].generation != 1 {
		t.Fatalf("%+v", got)
	}
	until := time.Date(2126, 1, 1, 0, 0, 0, 0, time.UTC)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil), spanner.UpdateMap("tr_settle_followup", map[string]any{
		"workspace_id": ws, "key_hash": "", "spend_window": "", "window_start": time.Unix(0, 0).UTC(), "claim_id": "a worker's",
		"due_at": until, "attempts": int64(2)}))
	writeSettles(t, s, charged)
	f := checks(t, db, false)
	if row := f[followUpOf(ws)]; len(f) != 4 || row.generation != 2 || row.claimID != text("a worker's") || row.attempts != 2 ||
		!row.dueAt.Time.Equal(until) {
		t.Errorf("%+v", f)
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
	if len(got) != 4 || tries != 2 {
		t.Errorf("%d rows after %d tries", len(got), tries)
	}
}
