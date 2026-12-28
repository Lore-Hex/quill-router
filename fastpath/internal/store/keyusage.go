package store

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// MissedUsage is a key's usage that its shard had no row for: booked on shard
// 0, or, for a key with no row at all, not booked.
type MissedUsage struct {
	KeyHash string
	Shard   int64
	Micro   int64
	BYOK    bool
	Booked  bool
}

// KeyUsageShard is the shard of a key's counters that takes an
// authorization's usage, of a key with shards of them
// (leased_key_usage_shard in src/trusted_router/storage_gcp_counters.py).
func KeyUsageShard(authorizationID string, shards int64) (int64, error) {
	if shards < 1 || shards > keywindow.MaxShards {
		return 0, fmt.Errorf("store: a key has 1 to %d usage shards, not %d", keywindow.MaxShards, shards)
	}
	sum := sha256.Sum256([]byte(authorizationID))
	return int64(binary.BigEndian.Uint64(sum[:8]) % uint64(shards)), nil // #nosec G115 -- under 64
}

// ReadKeyUsageShards reads how many shards of usage counters each key has, from
// the key itself by primary key, as key_usage_shard_count in
// src/trusted_router/storage_gcp_counters.py has it. A deleted key, and one
// whose count Python would refuse, has one, as Python's leased settle takes it
// for (LeasedKeyUsageShardCache): shard 0 takes the usage, or no row does.
func (s *Store) ReadKeyUsageShards(ctx context.Context, keyHashes []string) (map[string]int64, error) {
	out := make(map[string]int64, len(keyHashes))
	set := make([]spanner.KeySet, 0, len(keyHashes))
	for _, hash := range keyHashes {
		if _, seen := out[hash]; !seen {
			out[hash] = 1
			set = append(set, spanner.Key{"api_key", hash})
		}
	}
	if len(set) == 0 {
		return out, nil
	}
	ro := s.client.Single()
	defer ro.Close()
	err := ro.ReadWithOptions(ctx, "tr_entities", spanner.KeySets(set...), []string{"id", "body"},
		&spanner.ReadOptions{RequestTag: tag("settle-keys")}).Do(func(row *spanner.Row) error {
		var hash, body string
		if err := row.Columns(&hash, &body); err != nil {
			return err
		}
		out[hash] = usageShards(body)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// usageShards is the count that a key's body states, read as Python reads it: a
// number is cut to a whole one, and text can be one. Any that Python would refuse
// is 1.
func usageShards(body string) int64 {
	var key struct {
		Shards any  `json:"usage_shard_count"`
		Strict bool `json:"budget_strict"`
	}
	if json.Unmarshal([]byte(body), &key) != nil || key.Strict {
		return 1
	}
	n := 0.0
	switch count := key.Shards.(type) {
	case float64:
		n = math.Trunc(count)
	case string:
		whole, _ := strconv.ParseInt(strings.TrimSpace(count), 10, 32)
		n = float64(whole)
	}
	if n < 1 || n > keywindow.MaxShards {
		return 1
	}
	return int64(n)
}

// keyShard is a row of a key's counters.
type keyShard struct {
	keyHash string
	shard   int64
}

// usageRow is one usage counter of a key's row.
type usageRow struct {
	keyShard
	byok bool
}

// movedUsage is where the usage of a shard that takes none goes: to shard 0, or
// nowhere, for a key that had no row. Shard 0 of that one is tried all the same:
// a hand can have put it back since.
type movedUsage int

const (
	toShardZero movedUsage = iota + 1
	toNowhere
)

// shardsGone fails a commit whose usage found no row to take it on these.
type shardsGone struct{ rows []usageRow }

func (e *shardsGone) Error() string {
	return fmt.Sprintf("store: the usage of %d shards found no row that takes it", len(e.rows))
}

// bookUsageSQL adds @micro to one usage of a key's row and to its three
// windows, which a BYOK usage counts toward only if the key includes it, as
// release_key_statement in src/trusted_router/storage_gcp_counter_dml.py does
// for a settle that held nothing on the key. The current form matches only a
// row whose windows are all the commit's, and leaves their starts unwritten;
// the other starts each window that is over. Each seeks one row by
// (key_hash, shard).
func bookUsageSQL(byok, current bool) string {
	column, counted := "usage", "@micro"
	if byok {
		column, counted = "byok_usage", "IF(include_byok, @micro, 0)"
	}
	set, where := column+" = "+column+" + @micro", ""
	for _, w := range []string{"day", "week", "month"} {
		usage, start, floor := w+"_usage", w+"_start", "@"+w
		if current {
			set += ", " + usage + " = COALESCE(" + usage + ", 0) + " + counted
			where += " AND " + start + " IS NOT NULL AND " + start + " >= " + floor
			continue
		}
		over := start + " IS NULL OR " + start + " < " + floor
		set += ", " + usage + " = IF(" + over + ", " + counted + ", COALESCE(" + usage + ", 0) + " + counted + ")" +
			", " + start + " = IF(" + over + ", " + floor + ", " + start + ")"
	}
	return "@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_key_limit SET " + set +
		" WHERE key_hash = @key AND shard = @shard AND reserved >= 0" + where
}

// clocksApart is how far ahead of Spanner's the clock can be of a process that
// books usage too (turned). Those are milliseconds apart, so a start that is
// further ahead is no clock's, and nor is one at which no window of its length
// begins: the key's other rows do not follow it. The row that has it keeps it, as
// Python's own booking leaves it.
const clocksApart = time.Minute

// turned is the latest start on the rows of each key that comes just after now.
// Another process whose clock is ahead has then turned that row to the next
// window, and what it had of the last one is gone: usage booked there would be in
// a total that is short. The windows of that start take the key's usage.
func turned(now time.Time, rows map[keyShard]keyCounter) map[string]time.Time {
	out := map[string]time.Time{}
	for of, row := range rows {
		for i, start := range row.start {
			if start.Valid && start.Time.After(now) && start.Time.Sub(now) < clocksApart && start.Time.After(out[of.keyHash]) &&
				start.Time.Equal(keywindow.Floor(keywindow.Windows[i], start.Time)) {
				out[of.keyHash] = start.Time
			}
		}
	}
	return out
}

// bookKeyUsage adds the batch's usage to the keys' counters, a row at a time
// in one order, so that two batches queue rather than abort each other, in the
// windows of the time as it begins (or turned), which Python reads here too: the
// claims before it may have waited for longer than a window had left. The usage
// of a shard in moved goes where that says, and is told; any other that finds no
// row to take it fails the commit with shardsGone. It returns what each key has
// used too, in each window instance that took some of it.
//
// It locks all of a key's rows before it writes to one: two batches with a key,
// each on a shard of its own, then queue here, and the later sees what the
// other added, so that the two do not both miss what they spend together.
func (s *Store) bookKeyUsage(ctx context.Context, txn *spanner.ReadWriteTransaction, usage map[usageRow]int64,
	moved map[keyShard]movedUsage) ([]MissedUsage, []windowUsage, error) {
	if len(usage) == 0 {
		return nil, nil, nil
	}
	var missed []MissedUsage
	var keys []spanner.KeySet
	booked := make(map[usageRow]int64, len(usage))
	nowhere := map[string]bool{}
	for r := range usage {
		keys = append(keys, spanner.Key{r.keyHash}.AsPrefix())
	}
	before, err := readCounters(ctx, txn, keys)
	if err != nil {
		return nil, nil, err
	}
	has := map[string]bool{}
	for of := range before {
		has[of.keyHash] = true
	}
	for _, r := range inOrder(usage) {
		to := r
		// A row can have been put back since moved was found out, and takes its own.
		if where := moved[r.keyShard]; where != 0 && !before[r.keyShard].takes {
			missed = append(missed, MissedUsage{KeyHash: r.keyHash, Shard: r.shard, Micro: usage[r], BYOK: r.byok, Booked: true})
			nowhere[r.keyHash] = nowhere[r.keyHash] || where == toNowhere && !has[r.keyHash]
			to.shard = 0
		}
		sum, err := plus(booked[to], usage[r])
		if err != nil {
			return nil, nil, LocalError{Err: err}
		}
		booked[to] = sum
	}
	now, err := currentTime(ctx, txn)
	if err != nil {
		return nil, nil, err
	}
	if s.booksAt != nil {
		now = s.booksAt(now)
	}
	gone, err := addUsage(ctx, txn, booked, now, turned(now, before))
	if err != nil {
		return nil, nil, err
	}
	gone = slices.DeleteFunc(gone, func(r usageRow) bool {
		_, own := usage[r]
		if !nowhere[r.keyHash] || own && moved[r.keyShard] == 0 {
			// Shard 0's own usage is told of once it is in moved as well.
			return false
		}
		for i := range missed {
			// Both of a row's usages are, if either is.
			if missed[i].KeyHash == r.keyHash {
				missed[i].Booked = false
			}
		}
		return true
	})
	if len(gone) > 0 {
		return nil, nil, &shardsGone{gone}
	}
	after, err := readCounters(ctx, txn, keys)
	return missed, usageIn(before, after), err
}

// currentTime is Spanner's, as a statement of the transaction has it.
func currentTime(ctx context.Context, txn *spanner.ReadWriteTransaction) (now time.Time, err error) {
	err = txn.QueryWithOptions(ctx, spanner.Statement{SQL: "SELECT CURRENT_TIMESTAMP()"},
		spanner.QueryOptions{RequestTag: tag("write-settles")}).Do(func(row *spanner.Row) error { return row.Columns(&now) })
	return now, err
}

// findKeysSQL reads which of the keys have counters, and whether shard 0 takes
// usage. It seeks each by the prefix key_hash, of at most MaxShards rows.
const findKeysSQL = `SELECT key_hash, LOGICAL_OR(shard = 0 AND reserved >= 0) FROM tr_key_limit
 WHERE key_hash IN UNNEST(@keys) GROUP BY key_hash`

// moveUsage says in moved where the usage of shards that took none goes: to
// shard 0, or nowhere if the key has no row at all, as
// _release_key_or_skip_deleted in src/trusted_router/storage_gcp_authorize.py
// skips it. A key with rows of which shard 0 is not one that takes it is an
// error of its settles' own, which wait for a hand.
func (s *Store) moveUsage(ctx context.Context, gone []usageRow, moved map[keyShard]movedUsage) error {
	var keys []string
	for _, r := range gone {
		if len(keys) == 0 || keys[len(keys)-1] != r.keyHash {
			keys = append(keys, r.keyHash)
		}
	}
	zero := map[string]bool{}
	if err := s.client.Single().QueryWithOptions(ctx, spanner.Statement{SQL: findKeysSQL, Params: map[string]any{"keys": keys}},
		spanner.QueryOptions{RequestTag: tag("write-settles")}).Do(func(row *spanner.Row) error {
		var key string
		var takes bool
		if err := row.Columns(&key, &takes); err != nil {
			return err
		}
		zero[key] = takes
		return nil
	}); err != nil {
		return err
	}
	if s.usageMoved != nil {
		s.usageMoved()
	}
	for _, r := range gone {
		takes, exists := zero[r.keyHash]
		switch {
		case !exists:
			// Usage that was to move to shard 0 is of a key deleted since.
			for from := range moved {
				if from.keyHash == r.keyHash {
					moved[from] = toNowhere
				}
			}
			moved[r.keyShard] = toNowhere
		case takes && r.shard == 0:
			// It was put back since, and is tried again.
		case takes:
			moved[r.keyShard] = toShardZero
		default:
			return LocalError{Err: fmt.Errorf("store: a key's usage found neither shard %d nor a shard 0 that takes it", r.shard)}
		}
	}
	return nil
}

// inOrder are the usages, by key and then by shard.
func inOrder(usage map[usageRow]int64) []usageRow {
	rows := slices.Collect(maps.Keys(usage))
	slices.SortFunc(rows, func(a, b usageRow) int {
		byok := func(r usageRow) int {
			if r.byok {
				return 1
			}
			return 0
		}
		return cmp.Or(cmp.Compare(a.keyHash, b.keyHash), cmp.Compare(a.shard, b.shard), cmp.Compare(byok(a), byok(b)))
	})
	return rows
}

// addUsage adds to each row, in the windows of now or of its key's time in turned,
// and returns those that are not there or do not take it. Every row it looks at is
// locked by the first of its two passes.
func addUsage(ctx context.Context, txn *spanner.ReadWriteTransaction, usage map[usageRow]int64, now time.Time,
	turned map[string]time.Time) ([]usageRow, error) {
	rows := inOrder(usage)
	for _, current := range []bool{true, false} {
		if len(rows) == 0 {
			break
		}
		statements := make([]spanner.Statement, len(rows))
		for i, r := range rows {
			at, ok := turned[r.keyHash]
			if !ok {
				at = now
			}
			day, week, month := keywindow.Floors(at)
			statements[i] = spanner.Statement{SQL: bookUsageSQL(r.byok, current), Params: map[string]any{"micro": usage[r],
				"key": r.keyHash, "shard": r.shard, "day": day, "week": week, "month": month}}
		}
		counts, err := txn.BatchUpdateWithOptions(ctx, statements, spanner.QueryOptions{RequestTag: tag("write-settles")})
		if err != nil {
			return nil, err
		}
		var left []usageRow
		for i, n := range counts {
			if n == 0 {
				left = append(left, rows[i])
			}
		}
		rows = left
	}
	return rows, nil
}
