package store

import (
	"context"
	"math"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// followUpKey is a row of tr_settle_followup: a workspace's, with no key, no
// window and the epoch, or a key's for one instance of a window.
type followUpKey struct {
	workspace, keyHash string
	window             keywindow.Window
	start              time.Time
}

func followUpOf(workspace string) followUpKey {
	return followUpKey{workspace: workspace, start: time.Unix(0, 0).UTC()}
}

func (k followUpKey) spanner() spanner.Key {
	return spanner.Key{k.workspace, k.keyHash, string(k.window), k.start}
}

// followUp is what such a row says. The drain that makes the checks claims,
// puts off and finishes it (src/trusted_router/storage_gcp_settle_followups.py).
type followUp struct {
	generation          int64
	dueAt, pendingSince spanner.NullTime
	claimID             spanner.NullString
	claimedUntil        spanner.NullTime
	attempts            int64
	// A workspace's: the generation of the latest batch that charged, whose refill
	// check is still to be made, and the latest settle's facts.
	refill          spanner.NullInt64
	model, provider spanner.NullString
	calledAt        spanner.NullTime
	// A key's: its usage in the window instance, and whether its owner has been
	// told that it is over a budget there.
	total   spanner.NullInt64
	alerted bool
}

var followUpColumns = []string{"workspace_id", "key_hash", "spend_window", "window_start", "generation", "due_at",
	"pending_since", "claim_id", "claimed_until", "attempts", "refill_generation", "model", "provider", "called_at",
	"total", "alerted"}

// asked is what a batch asks of a row: of a workspace's, the checks of its
// latest settle, and a refill check if one of them charged; of a key's, a budget
// check of what it has used in the window instance, what the batch added there
// included.
type asked struct {
	charged         bool
	model, provider spanner.NullString
	calledAt        spanner.NullTime
	added           int64
	total           spanner.NullInt64
}

// with is the row once a batch at now has asked for that. It is due at once, or
// since it was, and its attempts start anew, also while a worker has it: that one
// sees the generation move and leaves the row due. The total of a key whose other
// shards have turned to their next window is no longer on them, so what is added
// counts on top of the last one told as well.
func (f followUp) with(a asked, now time.Time) followUp {
	f.generation++
	f.attempts = 0
	if !f.pendingSince.Valid {
		f.pendingSince = spanner.NullTime{Time: now, Valid: true}
	}
	if !f.dueAt.Valid || f.dueAt.Time.After(now) {
		f.dueAt = spanner.NullTime{Time: now, Valid: true}
	}
	if a.charged {
		f.refill = spanner.NullInt64{Int64: f.generation, Valid: true}
	}
	if !f.calledAt.Time.After(a.calledAt.Time) {
		f.model, f.provider, f.calledAt = a.model, a.provider, a.calledAt
	}
	if a.total.Valid {
		f.total = spanner.NullInt64{Int64: max(a.total.Int64, capped(f.total.Int64, a.added)), Valid: true}
	}
	return f
}

// followUps asks for the checks that follow the settles this transaction wrote
// (section 4.5): for each workspace a milestone, and a refill check if one of
// its settles charged; and for each key whose usage it booked a budget check of
// each window instance it was booked in. One whose owner has been told already
// asks for nothing more.
func followUps(ctx context.Context, txn *spanner.ReadWriteTransaction, settled []WonSettle, booked []windowUsage,
	now time.Time) ([]*spanner.Mutation, error) {
	asks := map[followUpKey]asked{}
	workspaces := map[string]string{}
	for _, w := range settled {
		workspaces[w.Rows.KeyHash] = w.Ref.Workspace
		of, at := followUpOf(w.Ref.Workspace), w.Rows.Generation.CreatedAt
		a := asks[of]
		if at.After(a.calledAt.Time) {
			a.model, a.provider = cut(w.Rows.Model, 200), cut(w.Rows.Provider, 100)
			a.calledAt = spanner.NullTime{Time: at, Valid: true}
		}
		a.charged = a.charged || w.Winner.Charge > 0
		asks[of] = a
	}
	for _, u := range booked {
		asks[followUpKey{workspaces[u.keyHash], u.keyHash, u.window, u.start}] = asked{added: u.added,
			total: spanner.NullInt64{Int64: u.total, Valid: true}}
	}
	keys := make([]spanner.KeySet, 0, len(asks))
	for k := range asks {
		keys = append(keys, k.spanner())
	}
	found := make(map[followUpKey]followUp, len(asks))
	// Locked as they will be written: two batches of one workspace queue here.
	err := txn.ReadWithOptions(ctx, "tr_settle_followup", spanner.KeySets(keys...), followUpColumns,
		&spanner.ReadOptions{RequestTag: tag("write-settles"), LockHint: sppb.ReadRequest_LOCK_HINT_EXCLUSIVE}).
		Do(func(row *spanner.Row) error {
			k, f, err := readFollowUp(row)
			found[k] = f
			return err
		})
	if err != nil {
		return nil, err
	}
	out := make([]*spanner.Mutation, 0, len(asks))
	for k, a := range asks {
		f := found[k]
		if f.alerted {
			continue
		}
		f = f.with(a, now)
		out = append(out, spanner.InsertOrUpdate("tr_settle_followup", followUpColumns, []any{k.workspace, k.keyHash,
			string(k.window), k.start, f.generation, f.dueAt, f.pendingSince, f.claimID, f.claimedUntil, f.attempts, f.refill,
			f.model, f.provider, f.calledAt, f.total, f.alerted}))
	}
	return out, nil
}

// readFollowUp reads a row of followUpColumns.
func readFollowUp(row *spanner.Row) (k followUpKey, f followUp, err error) {
	var window string
	err = row.Columns(&k.workspace, &k.keyHash, &window, &k.start, &f.generation, &f.dueAt, &f.pendingSince, &f.claimID,
		&f.claimedUntil, &f.attempts, &f.refill, &f.model, &f.provider, &f.calledAt, &f.total, &f.alerted)
	k.window, k.start = keywindow.Window(window), k.start.UTC()
	return k, f, err
}

// cut is what a column of n characters has room for.
func cut(s string, n int) spanner.NullString {
	if runes := []rune(s); len(runes) > n {
		s = string(runes[:n])
	}
	return spanner.NullString{StringVal: s, Valid: true}
}

// keyCounter is what a row of a key's counters has used in its three windows.
type keyCounter struct {
	usage [3]spanner.NullInt64
	start [3]spanner.NullTime
}

// readCounters reads every row of the keys' counters, each key's by its prefix,
// of at most keywindow.MaxShards rows, and locks them as they will be written.
func readCounters(ctx context.Context, txn *spanner.ReadWriteTransaction, keys []spanner.KeySet) (map[keyShard]keyCounter, error) {
	out := map[keyShard]keyCounter{}
	err := txn.ReadWithOptions(ctx, "tr_key_limit", spanner.KeySets(keys...), []string{"key_hash", "shard", "day_usage",
		"day_start", "week_usage", "week_start", "month_usage", "month_start"},
		&spanner.ReadOptions{RequestTag: tag("write-settles"), LockHint: sppb.ReadRequest_LOCK_HINT_EXCLUSIVE}).
		Do(func(row *spanner.Row) error {
			var of keyShard
			var c keyCounter
			err := row.Columns(&of.keyHash, &of.shard, &c.usage[0], &c.start[0], &c.usage[1], &c.start[1], &c.usage[2], &c.start[2])
			out[of] = c
			return err
		})
	return out, err
}

// windowUsage is what a batch added to a key's usage in one instance of a
// window, and what all of the key's rows have there now.
type windowUsage struct {
	keyHash      string
	window       keywindow.Window
	start        time.Time
	added, total int64
}

// usageIn is what the keys' rows have more after a batch than before it, in each
// window instance that it added to, and what they all have there. A row can have
// moved to the instance with the batch, and then has only what that added.
func usageIn(before, after map[keyShard]keyCounter) []windowUsage {
	type instance struct {
		keyHash string
		window  int
		start   time.Time
	}
	found := map[instance]windowUsage{}
	for of, c := range after {
		had := before[of]
		for i, window := range keywindow.Windows {
			at := instance{of.keyHash, i, c.start[i].Time.UTC()}
			added := c.usage[i].Int64
			if had.start[i].Valid == c.start[i].Valid && had.start[i].Time.Equal(c.start[i].Time) {
				added -= had.usage[i].Int64
			}
			u := found[at]
			found[at] = windowUsage{at.keyHash, window, at.start, capped(u.added, added), capped(u.total, c.usage[i].Int64)}
		}
	}
	var out []windowUsage
	for _, u := range found {
		if u.added > 0 {
			out = append(out, u)
		}
	}
	return out
}

// capped is the sum of two usages, or the most that there is room for: a check
// only asks whether a key is over a budget, and no batch fails for it.
func capped(a, b int64) int64 {
	if sum, err := plus(a, b); err == nil {
		return sum
	}
	return math.MaxInt64
}
