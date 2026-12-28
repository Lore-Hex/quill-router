package keycap

import (
	"math"
	"testing"

	"cloud.google.com/go/spanner"
)

func n(v int64) spanner.NullInt64 { return spanner.NullInt64{Int64: v, Valid: true} }

func row(shard, limit, usage, byok, reserved int64, include bool) Row {
	return Row{Shard: shard, Limit: n(limit), Usage: n(usage), BYOKUsage: n(byok), Reserved: n(reserved),
		IncludeBYOK: spanner.NullBool{Bool: include, Valid: true}}
}

// TestTheRoomIsPythonsHeadroomOfTheLeastRow: the room is the limit less the
// settled usage, less the BYOK usage when the row counts it, less Python's
// in-flight key holds, on the row with the least; the edge admits at ten
// holds exactly and passes one microdollar under.
func TestTheRoomIsPythonsHeadroomOfTheLeastRow(t *testing.T) {
	for _, v := range []struct {
		name  string
		limit int64
		rows  []Row
		hold  int64
		room  int64
		pass  string
	}{
		{"fresh", 1000, []Row{row(0, 1000, 0, 0, 0, true)}, 100, 1000, ""},
		{"one under", 1000, []Row{row(0, 1000, 1, 0, 0, true)}, 100, 999, PassNear},
		{"usage, byok and holds", 1000, []Row{row(0, 1000, 300, 200, 100, true)}, 40, 400, ""},
		{"byok not counted", 1000, []Row{row(0, 1000, 300, 5000, 100, false)}, 60, 600, ""},
		{"byok counted", 1000, []Row{row(0, 1000, 300, 5000, 100, true)}, 1, -4400, PassNear},
		{"the least of two rows", 1000, []Row{row(0, 600, 0, 0, 0, true), row(1, 400, 350, 0, 0, true)}, 5, 50, ""},
		{"one row low", 1000, []Row{row(0, 600, 0, 0, 0, true), row(1, 400, 351, 0, 0, true)}, 5, 49, PassNear},
		{"one row past its share", 1000, []Row{row(0, 600, 0, 0, 0, true), row(1, 400, 500, 0, 0, true)}, 1, -100,
			PassNear},
		{"zero hold at the cap", 1000, []Row{row(0, 1000, 1000, 0, 0, true)}, 0, 0, ""},
		{"zero hold past the cap", 1000, []Row{row(0, 1000, 1001, 0, 0, true)}, 0, -1, PassNear},
	} {
		got := Check(v.limit, len(v.rows), v.rows, v.hold, 0)
		if got.Pass != v.pass || got.Room != v.room || !got.Decided || got.Need != v.hold*Factor || got.Pending != 0 ||
			got.Admit() != (v.pass == "") {
			t.Errorf("%s: %+v, want room %d pass %q", v.name, got, v.room, v.pass)
		}
	}
}

// TestADoubtfulReadNeverAdmits: every row set Go does not read as a capped
// key's whole and current rows passes, with no room computed, however much
// room the rows it could read would leave.
func TestADoubtfulReadNeverAdmits(t *testing.T) {
	ok := row(0, 1000, 0, 0, 0, true)
	null := func(change func(*Row)) Row {
		r := ok
		change(&r)
		return r
	}
	for _, v := range []struct {
		name   string
		limit  int64
		shards int
		rows   []Row
		hold   int64
		pass   string
	}{
		{"no rows", 1000, 1, nil, 1, PassRows},
		{"a shard missing", 2000, 2, []Row{ok}, 1, PassRows},
		{"a shard too many", 1000, 1, []Row{ok, row(1, 0, 0, 0, 0, true)}, 1, PassRows},
		{"not shard zero", 1000, 1, []Row{row(1, 1000, 0, 0, 0, true)}, 1, PassRows},
		{"shards out of order", 2000, 2, []Row{row(1, 1000, 0, 0, 0, true), row(0, 1000, 0, 0, 0, true)}, 1, PassRows},
		{"no shard count", 1000, 0, nil, 1, PassRows},
		{"too many shards", 1000, MaxShards + 1, make([]Row, MaxShards+1), 1, PassRows},
		{"null usage", 1000, 1, []Row{null(func(r *Row) { r.Usage = spanner.NullInt64{} })}, 1, PassRows},
		{"null byok usage", 1000, 1, []Row{null(func(r *Row) { r.BYOKUsage = spanner.NullInt64{} })}, 1, PassRows},
		{"null reserved", 1000, 1, []Row{null(func(r *Row) { r.Reserved = spanner.NullInt64{} })}, 1, PassRows},
		{"null include_byok", 1000, 1, []Row{null(func(r *Row) { r.IncludeBYOK = spanner.NullBool{} })}, 1, PassRows},
		{"negative usage", 1000, 1, []Row{row(0, 1000, -1, 0, 0, true)}, 1, PassRows},
		{"negative byok usage", 1000, 1, []Row{row(0, 1000, 0, -1, 0, false)}, 1, PassRows},
		{"negative reserved", 1000, 1, []Row{row(0, 1000, 0, 0, -1, true)}, 1, PassRows},
		{"negative row limit", 1000, 2, []Row{row(0, 1001, 0, 0, 0, true), row(1, -1, 0, 0, 0, true)}, 1, PassRows},
		{"rows disagree on byok", 2000, 2, []Row{ok, row(1, 1000, 0, 0, 0, false)}, 1, PassRows},
		{"negative cap", -1, 1, []Row{ok}, 1, PassRows},
		{"negative hold", 1000, 1, []Row{ok}, -1, PassRows},
		{"the row uncapped", 1000, 1, []Row{null(func(r *Row) { r.Limit = spanner.NullInt64{} })}, 1, PassConfigDrift},
		{"one row uncapped", 2000, 2, []Row{ok, {Shard: 1, Usage: n(0), BYOKUsage: n(0), Reserved: n(0),
			IncludeBYOK: spanner.NullBool{Bool: true, Valid: true}}}, 1, PassConfigDrift},
		{"the cap was lowered", 500, 1, []Row{ok}, 1, PassConfigDrift},
		{"the cap was raised", 2000, 1, []Row{ok}, 1, PassConfigDrift},
		{"ten holds past int64", math.MaxInt64, 1, []Row{row(0, math.MaxInt64, 0, 0, 0, true)},
			math.MaxInt64/Factor + 1, PassOverflow},
		{"the limits' sum past int64", math.MaxInt64, 2, []Row{row(0, math.MaxInt64, 0, 0, 0, true),
			row(1, 1, 0, 0, 0, true)}, 1, PassOverflow},
		{"the room below int64", 1, 1, []Row{row(0, 1, math.MaxInt64, 0, math.MaxInt64, true)}, 1, PassOverflow},
	} {
		got := Check(v.limit, v.shards, v.rows, v.hold, 0)
		if got.Pass != v.pass || got.Decided || got.Admit() {
			t.Errorf("%s: %+v, want pass %q and nothing decided", v.name, got, v.pass)
		}
	}
	// The controls: the same row admits, and the largest hold ten of which
	// fit int64 is computed.
	if got := Check(1000, 1, []Row{ok}, 100, 0); !got.Admit() {
		t.Errorf("the control: %+v", got)
	}
	if got := Check(math.MaxInt64, 1, []Row{row(0, math.MaxInt64, 0, 0, 0, true)}, math.MaxInt64/Factor, 0); !got.Admit() {
		t.Errorf("the largest hold: %+v", got)
	}
}

// TestAZeroVerdictDoesNotAdmit: a Verdict nobody computed admits nothing.
func TestAZeroVerdictDoesNotAdmit(t *testing.T) {
	if (Verdict{}).Admit() || (Verdict{Pass: PassUnread}).Admit() || (Verdict{Decided: true, Pass: PassNear}).Admit() ||
		(Verdict{Decided: true, Pass: PassBusy}).Admit() || (Verdict{Pass: PassUntracked}).Admit() {
		t.Fatal("a verdict without a computed room, or with a pass, admits")
	}
}

// TestPendingIsOnTopOfTenHolds (docs/design/fast-admission-e2-soft-caps.md
// section 4.5): what the answering node answered on the key lately is added
// to the ten holds the room must reach. A room with ten holds but not the
// pending sum too is busy, a reason of its own; a room under ten holds is
// near whatever is pending; and a sum past int64 passes.
func TestPendingIsOnTopOfTenHolds(t *testing.T) {
	one := func(room int64) []Row { return []Row{row(0, 1_000_000, 1_000_000-room, 0, 0, true)} }
	for _, v := range []struct {
		name          string
		rows          []Row
		hold, pending int64
		need          int64
		pass          string
	}{
		{"nothing pending", one(1000), 100, 0, 1000, ""},
		{"exactly ten holds and the pending sum", one(1000), 50, 500, 1000, ""},
		{"one under", one(1000), 50, 501, 1001, PassBusy},
		{"ten holds exactly, one answered before", one(1000), 100, 100, 1100, PassBusy},
		{"twenty holds, ten answered before", one(2000), 100, 1000, 2000, ""},
		{"twenty holds, eleven answered before", one(2000), 100, 1100, 2100, PassBusy},
		{"under ten holds is near, not busy", one(999), 100, 5000, 6000, PassNear},
		{"past the cap is near", one(-5), 1, 0, 10, PassNear},
		{"a zero hold waits for the pending sum", one(4), 0, 5, 5, PassBusy},
		{"a zero hold with the pending sum", one(5), 0, 5, 5, ""},
		{"a zero hold past the cap", one(-1), 0, 5, 5, PassNear},
		{"the least of two rows", []Row{row(0, 500_000, 0, 0, 0, true), row(1, 500_000, 498_900, 0, 0, true)}, 100,
			100, 1100, ""},
		{"the least of two rows, one under", []Row{row(0, 500_000, 0, 0, 0, true), row(1, 500_000, 498_901, 0, 0, true)},
			100, 100, 1100, PassBusy},
	} {
		got := Check(1_000_000, len(v.rows), v.rows, v.hold, v.pending)
		if got.Pass != v.pass || !got.Decided || got.Need != v.need || got.Pending != v.pending ||
			got.Admit() != (v.pass == "") {
			t.Errorf("%s: %+v, want need %d pass %q", v.name, got, v.need, v.pass)
		}
	}
	big := []Row{row(0, math.MaxInt64, 0, 0, 0, true)}
	for _, v := range []struct {
		name          string
		rows          []Row
		limit         int64
		hold, pending int64
		pass          string
	}{
		{"a negative pending sum", one(1000), 1_000_000, 1, -1, PassRows},
		{"ten holds and the pending sum past int64", big, math.MaxInt64, math.MaxInt64 / Factor, 8, PassOverflow},
		{"the pending sum at int64's end", big, math.MaxInt64, 1, math.MaxInt64, PassOverflow},
		{"rows in doubt, whatever is pending", nil, 1_000_000, 1, 5, PassRows},
		{"the cap lowered, whatever is pending", one(1000), 500, 1, 5, PassConfigDrift},
	} {
		got := Check(v.limit, 1, v.rows, v.hold, v.pending)
		if got.Pass != v.pass || got.Decided || got.Admit() {
			t.Errorf("%s: %+v, want pass %q and nothing decided", v.name, got, v.pass)
		}
	}
	// The control: the largest sum that fits is computed.
	if got := Check(math.MaxInt64, 1, big, math.MaxInt64/Factor, 7); !got.Admit() || got.Need != math.MaxInt64 {
		t.Errorf("the largest need: %+v", got)
	}
}

// TestRefusesIsPythonsRefusalOnEveryRowAndPooled (section 6, the cap race):
// Python refuses a hold on a capped key only when no row has the room for
// it and the rows' rooms together do not either (its repair moves shares
// when they do). Refuses says so only of rows that are the cap's, whole and
// current.
func TestRefusesIsPythonsRefusalOnEveryRowAndPooled(t *testing.T) {
	two := func(a, b int64) []Row {
		return []Row{row(0, 500, 500-a, 0, 0, true), row(1, 500, 500-b, 0, 0, true)}
	}
	for _, v := range []struct {
		name   string
		limit  int64
		shards int
		rows   []Row
		hold   int64
		why    string
	}{
		{"one row under the hold", 1000, 1, []Row{row(0, 1000, 995, 0, 0, true)}, 6, ""},
		{"one row with the hold exactly", 1000, 1, []Row{row(0, 1000, 994, 0, 0, true)}, 6, RefusesRoom},
		{"one row spent", 1000, 1, []Row{row(0, 1000, 1000, 0, 0, true)}, 1, ""},
		{"one row past the cap", 1000, 1, []Row{row(0, 1000, 1500, 0, 0, true)}, 1, ""},
		{"held by Python", 1000, 1, []Row{row(0, 1000, 0, 0, 995, true)}, 6, ""},
		{"byok counted", 1000, 1, []Row{row(0, 1000, 0, 995, 0, true)}, 6, ""},
		{"byok not counted", 1000, 1, []Row{row(0, 1000, 0, 995, 0, false)}, 6, RefusesRoom},
		{"two rows, neither nor both", 1000, 2, two(2, 3), 6, ""},
		{"two rows, both together", 1000, 2, two(3, 4), 6, RefusesRoom},
		{"two rows, both together exactly", 1000, 2, two(3, 3), 6, RefusesRoom},
		{"two rows, one has it", 1000, 2, two(0, 6), 6, RefusesRoom},
		{"two rows, one has it, the other past its share", 1000, 2, two(-100, 105), 6, RefusesRoom},
		{"two rows, one past its share takes the pool under", 1000, 2, two(-100, 5), 6, ""},
		{"a zero hold with room", 1000, 1, []Row{row(0, 1000, 1000, 0, 0, true)}, 0, RefusesRoom},
		{"a zero hold past the cap", 1000, 1, []Row{row(0, 1000, 1001, 0, 0, true)}, 0, ""},
		// Rows that are not the cap's, whole and current, confirm nothing.
		{"no rows", 1000, 1, nil, 6, PassRows},
		{"a shard missing", 1000, 2, []Row{row(0, 1000, 1000, 0, 0, true)}, 6, PassRows},
		{"a shard too many", 1000, 1, two(0, 0), 6, PassRows},
		{"the cap was lowered", 1000, 1, []Row{row(0, 500, 500, 0, 0, true)}, 6, PassConfigDrift},
		{"the cap was removed", 1000, 1, []Row{{Shard: 0, Usage: n(1000), BYOKUsage: n(0), Reserved: n(0),
			IncludeBYOK: spanner.NullBool{Bool: true, Valid: true}}}, 6, PassConfigDrift},
		{"a null counter", 1000, 1, []Row{{Shard: 0, Limit: n(1000), BYOKUsage: n(0), Reserved: n(0),
			IncludeBYOK: spanner.NullBool{Bool: true, Valid: true}}}, 6, PassRows},
		{"the room below int64", 1, 1, []Row{row(0, 1, math.MaxInt64, 0, math.MaxInt64, true)}, 6, PassOverflow},
		{"a negative hold", 1000, 1, []Row{row(0, 1000, 1000, 0, 0, true)}, -1, PassRows},
	} {
		got := Refuses(v.limit, v.shards, v.rows, v.hold)
		if got.Why != v.why || got.Refuses != (v.why == "") {
			t.Errorf("%s: %+v, want why %q", v.name, got, v.why)
		}
		// The rooms are given exactly where the rows are the cap's: when it
		// refuses, or when the rows still hold the hold.
		if got.Measured != (v.why == "" || v.why == RefusesRoom) || (!got.Measured && (got.Most != 0 || got.Pooled != 0)) {
			t.Errorf("%s: measured %v with rooms %d and %d", v.name, got.Measured, got.Most, got.Pooled)
		}
	}
	// The rooms a reader of a race is given: the largest row's and all
	// together.
	if got := Refuses(1000, 2, two(-100, 105), 6); got.Most != 105 || got.Pooled != 5 || got.Refuses {
		t.Errorf("the rooms of rows past their share: %+v", got)
	}
	if got := Refuses(1000, 2, two(2, 3), 6); got.Most != 3 || got.Pooled != 5 || !got.Refuses {
		t.Errorf("the rooms of rows that refuse: %+v", got)
	}
	// A reading nobody made refuses nothing.
	if (Refusal{}).Refuses {
		t.Error("the zero reading refuses")
	}
}
