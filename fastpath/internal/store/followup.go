package store

import (
	"cmp"
	"context"
	"slices"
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
	attempts            int64
	// A workspace's: the latest settle's.
	model, provider spanner.NullString
	calledAt        spanner.NullTime
	// A key's: its usage in the window instance.
	total spanner.NullInt64
}

var followUpColumns = []string{"workspace_id", "key_hash", "spend_window", "window_start", "generation", "due_at",
	"pending_since", "claim_id", "attempts", "model", "provider", "called_at", "total"}

// after is the row with what a batch at now asks for on top of it, f being the
// one it finds. It is due at once, unless a worker has it: that one sees the
// generation move and leaves the row due. A total only grows here: a shard
// whose own window has turned since has lost what it had of this one.
func (f followUp) after(asked followUp, now time.Time) followUp {
	asked.generation = f.generation + 1
	asked.pendingSince = f.pendingSince
	if !f.pendingSince.Valid {
		asked.pendingSince = spanner.NullTime{Time: now, Valid: true}
	}
	if f.calledAt.Valid && f.calledAt.Time.After(asked.calledAt.Time) {
		asked.model, asked.provider, asked.calledAt = f.model, f.provider, f.calledAt
	}
	if f.total.Valid {
		asked.total.Int64 = max(asked.total.Int64, f.total.Int64)
	}
	asked.dueAt = spanner.NullTime{Time: now, Valid: true}
	if f.claimID.Valid {
		asked.dueAt, asked.claimID, asked.attempts = f.dueAt, f.claimID, f.attempts
	} else if f.dueAt.Valid && f.dueAt.Time.Before(now) {
		asked.dueAt = f.dueAt
	}
	return asked
}

// followUps asks for the checks that follow the settles this transaction wrote
// (section 4.5): for each workspace a refill check and a milestone, and for each
// key whose usage it booked, on the shards in booked, a budget check for each
// window instance it was booked in, with the key's total there. It reads every
// counter of those keys, so two batches with one key, on whichever of its
// shards, do not both miss what they spend together; Spanner has one of them
// begin again if each holds a shard that the other reads.
func followUps(ctx context.Context, txn *spanner.ReadWriteTransaction, settled []WonSettle, booked []keyShard,
	now time.Time) ([]*spanner.Mutation, error) {
	asked := map[followUpKey]followUp{}
	workspaces := map[string]string{}
	for _, w := range settled {
		workspaces[w.Rows.KeyHash] = w.Ref.Workspace
		of, at := followUpOf(w.Ref.Workspace), w.Rows.Generation.CreatedAt
		if last, has := asked[of]; !has || at.After(last.calledAt.Time) {
			asked[of] = followUp{model: cut(w.Rows.Model, 200), provider: cut(w.Rows.Provider, 100),
				calledAt: spanner.NullTime{Time: at, Valid: true}}
		}
	}
	if err := keyTotals(ctx, txn, booked, func(hash string, window keywindow.Window, start time.Time, total int64) {
		asked[followUpKey{workspaces[hash], hash, window, start}] = followUp{total: spanner.NullInt64{Int64: total, Valid: true}}
	}); err != nil {
		return nil, err
	}
	keys := make([]spanner.KeySet, 0, len(asked))
	for k := range asked {
		keys = append(keys, k.spanner())
	}
	found := make(map[followUpKey]followUp, len(asked))
	// Locked as they will be written: two batches of one workspace queue here.
	err := txn.ReadWithOptions(ctx, "tr_settle_followup", spanner.KeySets(keys...), followUpColumns,
		&spanner.ReadOptions{RequestTag: tag("write-settles"), LockHint: sppb.ReadRequest_LOCK_HINT_EXCLUSIVE}).
		Do(func(row *spanner.Row) error {
			var k followUpKey
			var window string
			var f followUp
			if err := row.Columns(&k.workspace, &k.keyHash, &window, &k.start, &f.generation, &f.dueAt, &f.pendingSince,
				&f.claimID, &f.attempts, &f.model, &f.provider, &f.calledAt, &f.total); err != nil {
				return err
			}
			k.window, k.start = keywindow.Window(window), k.start.UTC()
			found[k] = f
			return nil
		})
	if err != nil {
		return nil, err
	}
	out := make([]*spanner.Mutation, 0, len(asked))
	for k, f := range asked {
		f = found[k].after(f, now)
		out = append(out, spanner.InsertOrUpdate("tr_settle_followup", followUpColumns, []any{k.workspace, k.keyHash,
			string(k.window), k.start, f.generation, f.dueAt, f.pendingSince, f.claimID, f.attempts, f.model, f.provider,
			f.calledAt, f.total}))
	}
	return out, nil
}

// cut is what a column of n characters has room for.
func cut(s string, n int) spanner.NullString {
	if runes := []rune(s); len(runes) > n {
		s = string(runes[:n])
	}
	return spanner.NullString{StringVal: s, Valid: true}
}

// keyTotals tells, for each key with a shard in booked, what the key has used in
// each window instance those shards are in, over all of its shards. It reads the
// keys' rows by the prefix key_hash, of at most keywindow.MaxShards each.
func keyTotals(ctx context.Context, txn *spanner.ReadWriteTransaction, booked []keyShard,
	tell func(hash string, window keywindow.Window, start time.Time, total int64)) error {
	if len(booked) == 0 {
		return nil
	}
	type counter struct {
		keyShard
		usage [3]spanner.NullInt64
		start [3]spanner.NullTime
	}
	var rows []counter
	var keys []spanner.KeySet
	for i, b := range booked {
		if i == 0 || booked[i-1].keyHash != b.keyHash {
			keys = append(keys, spanner.Key{b.keyHash}.AsPrefix())
		}
	}
	err := txn.ReadWithOptions(ctx, "tr_key_limit", spanner.KeySets(keys...), []string{"key_hash", "shard", "day_usage",
		"day_start", "week_usage", "week_start", "month_usage", "month_start"}, &spanner.ReadOptions{RequestTag: tag("write-settles")}).
		Do(func(row *spanner.Row) error {
			var c counter
			if err := row.Columns(&c.keyHash, &c.shard, &c.usage[0], &c.start[0], &c.usage[1], &c.start[1], &c.usage[2],
				&c.start[2]); err != nil {
				return err
			}
			rows = append(rows, c)
			return nil
		})
	if err != nil {
		return err
	}
	for i, window := range keywindow.Windows {
		type instance struct {
			keyHash string
			start   time.Time
		}
		totals, in := map[instance]int64{}, map[instance]bool{}
		for _, c := range rows {
			// A shard that no usage is in yet has no start, and is in no instance of booked's.
			at := instance{c.keyHash, c.start[i].Time.UTC()}
			if totals[at], err = plus(totals[at], c.usage[i].Int64); err != nil {
				return LocalError{Err: err}
			}
			in[at] = in[at] || slices.Contains(booked, c.keyShard)
		}
		for at, total := range totals {
			if in[at] {
				tell(at.keyHash, window, at.start, total)
			}
		}
	}
	return nil
}

// shardsOf are the rows that took usage, each once, in order.
func shardsOf(usage map[usageRow]int64) []keyShard {
	var out []keyShard
	for r := range usage {
		out = append(out, r.keyShard)
	}
	slices.SortFunc(out, func(a, b keyShard) int {
		return cmp.Or(cmp.Compare(a.keyHash, b.keyHash), cmp.Compare(a.shard, b.shard))
	})
	return slices.Compact(out)
}
