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
		got := Check(v.limit, len(v.rows), v.rows, v.hold)
		if got.Pass != v.pass || got.Room != v.room || !got.Decided || got.Need != v.hold*Factor ||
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
		got := Check(v.limit, v.shards, v.rows, v.hold)
		if got.Pass != v.pass || got.Decided || got.Admit() {
			t.Errorf("%s: %+v, want pass %q and nothing decided", v.name, got, v.pass)
		}
	}
	// The controls: the same row admits, and the largest hold ten of which
	// fit int64 is computed.
	if got := Check(1000, 1, []Row{ok}, 100); !got.Admit() {
		t.Errorf("the control: %+v", got)
	}
	if got := Check(math.MaxInt64, 1, []Row{row(0, math.MaxInt64, 0, 0, 0, true)}, math.MaxInt64/Factor); !got.Admit() {
		t.Errorf("the largest hold: %+v", got)
	}
}

// TestAZeroVerdictDoesNotAdmit: a Verdict nobody computed admits nothing.
func TestAZeroVerdictDoesNotAdmit(t *testing.T) {
	if (Verdict{}).Admit() || (Verdict{Pass: PassUnread}).Admit() || (Verdict{Decided: true, Pass: PassNear}).Admit() {
		t.Fatal("a verdict without a computed room, or with a pass, admits")
	}
}
