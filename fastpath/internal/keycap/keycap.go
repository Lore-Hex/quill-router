// Package keycap is the edge's soft check of a key's lifetime spend cap
// (docs/design/fast-admission-e2-soft-caps.md section 4): the room Python's
// authorize leaves under the cap on each of the key's tr_key_limit rows, as
// storage_gcp_counter_dml.reserve_key_statement computes it,
//
//	limit_micro - usage - IF(include_byok, byok_usage, 0) - reserved
//
// and the rule that the edge answers only a request whose hold fits Factor
// times into the least of them. Python reserves a capped key's hold from one
// row's share of the cap (docs/design/key-usage-row-sharding.md), so with
// that much room on every row its own reserve accepts the request on
// whichever row it tries first.
//
// It is pure: no clock, no I/O, no imports from the edge. The caller reads
// the rows, strongly and whole, for each request. Where Go cannot be sure of
// what it read, the Verdict carries a Pass reason and the edge hands the
// request to Python; a Verdict admits only when Pass is empty.
//
// fastpath/testdata/key_cap_vectors_v1.json, written by
// scripts/fastpath/key_cap_vectors.py from Python's own reserve statement,
// holds this package to Python (vectors_test.go).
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
	// The read failed or ran past its deadline. Set by the caller, not here.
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
	// Need is Factor times the hold: what Room must reach.
	Need int64
	// Pass is "" or a key_cap.* reason; any reason hands the request to
	// Python.
	Pass string
}

// Admit reports that the edge may answer: the room computed, and at least
// Factor holds.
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

// Check is the cap check over rows already read (strongly, in shard
// order, the key's whole prefix) for a key whose cached body carries the
// lifetime limit and usage_shard_count shards, for a credits request whose
// key hold Python would take is hold (the request's estimate, its spend
// ceiling: authorize_atomic reserves the estimate on the key, never the
// smaller credit reservation). It sets Pass, in order: rows, config_drift
// (a row with no limit), overflow, config_drift (the limits' sum), near.
//
// The request is a credits request (the edge passes BYOK candidates before
// this), so Python's reserve predicate "@is_byok = FALSE OR include_byok"
// holds on every row, and BYOK usage counts against the cap exactly when
// the row's include_byok says so.
func Check(limit int64, shards int, rows []Row, hold int64) Verdict {
	// A cap or a hold below zero is none the edge passes here (gwstate reads
	// the cap as a JSON integer of at least zero, and an estimate is a
	// price): refused with the rows rather than computed on.
	if shards < 1 || shards > MaxShards || len(rows) != shards || limit < 0 || hold < 0 {
		return Verdict{Pass: PassRows}
	}
	drift := false
	for i, r := range rows {
		if r.Shard != int64(i) {
			return Verdict{Pass: PassRows}
		}
		if !r.Usage.Valid || !r.BYOKUsage.Valid || !r.Reserved.Valid || !r.IncludeBYOK.Valid ||
			r.Usage.Int64 < 0 || r.BYOKUsage.Int64 < 0 || r.Reserved.Int64 < 0 ||
			r.IncludeBYOK.Bool != rows[0].IncludeBYOK.Bool || (r.Limit.Valid && r.Limit.Int64 < 0) {
			return Verdict{Pass: PassRows}
		}
		if !r.Limit.Valid {
			// Uncapped on the row, capped in the cached body.
			drift = true
		}
	}
	if drift {
		return Verdict{Pass: PassConfigDrift}
	}
	if hold > math.MaxInt64/Factor {
		return Verdict{Pass: PassOverflow}
	}
	var total, room int64
	for i, r := range rows {
		var ok bool
		if total, ok = addInt64(total, r.Limit.Int64); !ok {
			return Verdict{Pass: PassOverflow}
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
			return Verdict{Pass: PassOverflow}
		}
		if i == 0 || left < room {
			room = left
		}
	}
	// partition_key_limit and the escrow rebalance keep the rows' limits
	// summing to the configured cap, written with the entity in one commit:
	// another sum is a cap the cached body does not carry.
	if total != limit {
		return Verdict{Pass: PassConfigDrift}
	}
	v := Verdict{Decided: true, Room: room, Need: hold * Factor}
	if room < v.Need {
		v.Pass = PassNear
	}
	return v
}
