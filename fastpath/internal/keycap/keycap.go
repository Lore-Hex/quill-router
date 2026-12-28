// Package keycap is the edge's soft check of a key's lifetime spend cap
// (docs/design/fast-admission-e2-soft-caps.md section 4): the room Python's
// authorize leaves under the cap on each of the key's tr_key_limit rows, as
// storage_gcp_counter_dml.reserve_key_statement computes it,
//
//	limit_micro - usage - IF(include_byok, byok_usage, 0) - reserved
//
// and the rule that the edge answers only a request whose hold fits Factor
// times into the least of them, with what the answering node itself answered
// on the key lately on top (pending). Python reserves a capped key's hold
// from one row's share of the cap (docs/design/key-usage-row-sharding.md), so
// with that much room on every row its own reserve accepts the request on
// whichever row it tries first.
//
// It is pure: no clock, no I/O, no imports from the edge. The caller reads
// the rows, strongly and whole, for each request, and keeps the pending sum
// (edge/cappending.go). Where Go cannot be sure of what it read, the Verdict
// carries a Pass reason and the edge hands the request to Python; a Verdict
// admits only when Pass is empty.
//
// fastpath/testdata/key_cap_vectors_v1.json, written by
// scripts/fastpath/key_cap_vectors.py from Python's own reserve statement,
// holds this package to Python (vectors_test.go). The pending term is the
// edge's alone: Python has no counterpart, and the vectors hold it to plain
// arithmetic.
package keycap

import (
	"math"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// Factor is how many times a request's hold must fit into the room left
// under the cap before the edge answers it (section 4.1). Pinned in the
// vectors' header.
const Factor = 10

// MaxShards is storage_gcp_counters.MAX_KEY_USAGE_SHARDS.
const MaxShards = keywindow.MaxShards

// Pass reasons (section 4.4). Every one hands the request to Python.
const (
	// The read failed or ran past its deadline, or the check came to no
	// verdict. Set by the caller, not here.
	PassUnread = "key_cap.unread"
	// No rows, or not exactly shards 0..n-1 (or a shard count outside
	// 1..MaxShards), or a row Go does not read as Python's writers leave
	// one: a NULL or negative counter, a negative limit, or rows that
	// disagree on include_byok. Python answers a missing row 402
	// (KEY_MISSING) and raises on the others where it reads them whole.
	PassRows = "key_cap.rows"
	// A row carries no limit (Python's reserve then takes no hold and
	// admits), or the rows' limits do not add up to the cap the cached key
	// carries: the cap changed since the edge read the key.
	PassConfigDrift = "key_cap.config_drift"
	// A sum, a difference or the product left int64, where Python's
	// integers would not.
	PassOverflow = "key_cap.overflow"
	// The least room is below Factor holds: the key is near its cap, or
	// past it. Python answers, with its own hold or its 402.
	PassNear = "key_cap.near"
	// The least room holds Factor holds, but not with what this node
	// answered on the key lately on top (pending, section 4.5): those
	// requests may not be in the key's usage yet. Python answers, with its
	// own hold.
	PassBusy = "key_cap.busy"
	// This node cannot say what it answered on the key lately (it started
	// within the pending window, or its table of keys was full): pending is
	// not known, and never taken for zero. Set by the caller, not here.
	PassUntracked = "key_cap.untracked"
)

// Row is one tr_key_limit shard as the edge reads it for a capped key: the
// cap columns Python's reserve reads, and the same row's window columns, so
// a key with a cap and spend windows is checked on one read. Every column
// is read nullable; a NULL in a column production declares NOT NULL is a
// row Go does not read as Python does (PassRows).
type Row struct {
	Shard                      int64
	Limit                      spanner.NullInt64 // limit_micro, this row's share of the cap
	Usage, BYOKUsage, Reserved spanner.NullInt64
	IncludeBYOK                spanner.NullBool
	Windows                    keywindow.Row
}

// Verdict is the edge's reading of one cap check.
type Verdict struct {
	// Decided: Go computed the room, in Room. False when the rows, the cap
	// or an overflow kept it from doing so.
	Decided bool
	// Room is the least room among the key's rows, Python's own headroom of
	// the row with the least; it may be negative (a cap lowered below the
	// spend, or an overshoot).
	Room int64
	// Need is what Room must reach: Factor times the hold, plus Pending.
	Need int64
	// Pending is the pending sum the check was given.
	Pending int64
	// Pass is "" or a key_cap.* reason; any reason hands the request to
	// Python.
	Pass string
}

// Admit reports that the edge may answer: the room computed, and at least
// Factor holds and the pending sum.
func (v Verdict) Admit() bool { return v.Pass == "" && v.Decided }

func addInt64(a, b int64) (int64, bool) {
	s := a + b
	if (b > 0 && s < a) || (b < 0 && s > a) {
		return 0, false
	}
	return s, true
}

// subInt64 is a - b for b >= 0 (the counters are checked non-negative
// before it is called).
func subInt64(a, b int64) (int64, bool) { return addInt64(a, -b) }

// rooms are the rows' rooms: the least, the largest and their sum (int64's
// least where the sum is below it).
type rooms struct{ least, most, pooled int64 }

// measure reads the rows of a key whose cached body carries the lifetime
// limit and usage_shard_count shards: each row's room as the reserve
// statement computes it. Its reason is "" when the rows are the cap's, whole
// and current; else, in order, PassRows, PassConfigDrift (a row with no
// limit), PassOverflow, PassConfigDrift (the limits' sum).
func measure(limit int64, shards int, rows []Row) (rooms, string) {
	if shards < 1 || shards > MaxShards || len(rows) != shards || limit < 0 {
		return rooms{}, PassRows
	}
	drift := false
	for i, r := range rows {
		if r.Shard != int64(i) {
			return rooms{}, PassRows
		}
		if !r.Usage.Valid || !r.BYOKUsage.Valid || !r.Reserved.Valid || !r.IncludeBYOK.Valid ||
			r.Usage.Int64 < 0 || r.BYOKUsage.Int64 < 0 || r.Reserved.Int64 < 0 ||
			r.IncludeBYOK.Bool != rows[0].IncludeBYOK.Bool || (r.Limit.Valid && r.Limit.Int64 < 0) {
			return rooms{}, PassRows
		}
		if !r.Limit.Valid {
			// Uncapped on the row, capped in the cached body.
			drift = true
		}
	}
	if drift {
		return rooms{}, PassConfigDrift
	}
	var total int64
	var out rooms
	for i, r := range rows {
		var ok bool
		if total, ok = addInt64(total, r.Limit.Int64); !ok {
			return rooms{}, PassOverflow
		}
		// The statement's own order: the limit, less usage, less the BYOK
		// usage the row counts, less what is reserved.
		left, ok := subInt64(r.Limit.Int64, r.Usage.Int64)
		if ok && r.IncludeBYOK.Bool {
			left, ok = subInt64(left, r.BYOKUsage.Int64)
		}
		if ok {
			left, ok = subInt64(left, r.Reserved.Int64)
		}
		if !ok {
			return rooms{}, PassOverflow
		}
		// No row's room is above its limit, and the limits' sum fits, so the
		// rooms' sum can only leave int64 downwards: held at its least, which
		// is below any hold.
		if out.pooled, ok = addInt64(out.pooled, left); !ok {
			out.pooled = math.MinInt64
		}
		if i == 0 || left < out.least {
			out.least = left
		}
		if i == 0 || left > out.most {
			out.most = left
		}
	}
	// partition_key_limit and the escrow rebalance keep the rows' limits
	// summing to the configured cap, written with the entity in one commit:
	// another sum is a cap the cached body does not carry.
	if total != limit {
		return rooms{}, PassConfigDrift
	}
	return out, ""
}

// Check is the cap check over rows already read (strongly, in shard order,
// the key's whole prefix) for a key whose cached body carries the lifetime
// limit and usage_shard_count shards, for a credits request whose key hold
// Python would take is hold (the request's estimate, its spend ceiling:
// authorize_atomic reserves the estimate on the key, never the smaller
// credit reservation), on a node that answered pending microdollars of
// estimates on the key lately (0 where none is kept, as in the shadow). It
// admits only when
//
//	the least room >= Factor*hold + pending
//
// and sets Pass, in order: rows, config_drift (a row with no limit),
// overflow (the rows' sums), config_drift (the limits' sum), overflow (the
// need), near (under Factor holds), busy (under Factor holds and pending).
//
// The request is a credits request (the edge passes BYOK candidates before
// this), so Python's reserve predicate "@is_byok = FALSE OR include_byok"
// holds on every row, and BYOK usage counts against the cap exactly when
// the row's include_byok says so.
func Check(limit int64, shards int, rows []Row, hold, pending int64) Verdict {
	// A hold or a pending sum below zero is none the edge passes here (an
	// estimate is a price, and pending a sum of estimates): refused with the
	// rows rather than computed on.
	if hold < 0 || pending < 0 {
		return Verdict{Pass: PassRows}
	}
	room, why := measure(limit, shards, rows)
	if why != "" {
		return Verdict{Pass: why}
	}
	if hold > math.MaxInt64/Factor {
		return Verdict{Pass: PassOverflow}
	}
	holds := hold * Factor
	need, ok := addInt64(holds, pending)
	if !ok {
		return Verdict{Pass: PassOverflow}
	}
	v := Verdict{Decided: true, Room: room.least, Need: need, Pending: pending}
	switch {
	case room.least < holds:
		v.Pass = PassNear
	case room.least < need:
		v.Pass = PassBusy
	}
	return v
}

// The reasons Refuses gives beside the Pass reasons of a row set it does
// not read.
const (
	// RefusesRoom: some row, or the rows together, still hold the hold:
	// Python's reserve would take it now.
	RefusesRoom = "room"
)

// Refusal is Refuses' reading of a key's rows for a hold.
type Refusal struct {
	// Refuses: Python's reserve refuses the hold on these rows however it
	// tries. It is never the zero value's answer: only rows read as the
	// cap's, whole and current, with no room for the hold, set it.
	Refuses bool
	// Why is "" when it refuses, else RefusesRoom, or the Pass reason of a
	// row set that is not the cap's, whole and current.
	Why string
	// Measured: the rows are the cap's, whole and current. Most is then the
	// largest row's room and Pooled the rows' rooms together (int64's least
	// where their sum is below it).
	Measured     bool
	Most, Pooled int64
}

// Refuses reports whether Python's reserve refuses hold on these rows
// however it tries, for the shadow's confirmation of a cap race (section
// 6): the rows are the cap's, whole and current (as Check reads them), and
// neither the largest row's room nor the rows' rooms together reach the
// hold. Those are Python's own two tests: its reserve takes a hold from any
// one row that has the room, and its repair of a key with several rows moves
// shares when the pooled room covers the hold
// (storage_gcp_key_escrow.rebalance_key_limit_headroom).
func Refuses(limit int64, shards int, rows []Row, hold int64) Refusal {
	if hold < 0 {
		return Refusal{Why: PassRows}
	}
	room, reason := measure(limit, shards, rows)
	if reason != "" {
		return Refusal{Why: reason}
	}
	out := Refusal{Measured: true, Most: room.most, Pooled: room.pooled}
	if room.most >= hold || room.pooled >= hold {
		out.Why = RefusesRoom
		return out
	}
	out.Refuses = true
	return out
}
