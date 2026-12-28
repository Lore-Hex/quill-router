package store

import (
	"context"
	"errors"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// keyCapColumns are the tr_key_limit columns the edge's cap check reads
// (docs/design/fast-admission-e2-soft-caps.md section 4.3): the shard, the
// four columns Python's reserve statement computes a row's room from
// (storage_gcp_counter_dml.reserve_key_statement: limit_micro, usage,
// byok_usage and reserved) and include_byok, which says whether BYOK usage
// counts; then the window columns ReadKeyWindows reads, in its order, so a
// key with a cap and spend windows is checked on this one read.
var keyCapColumns = append([]string{"shard", "limit_micro", "usage", "byok_usage", "reserved", "include_byok"},
	keyWindowColumns[1:]...)

// ReadKeyCap reads every tr_key_limit row of a key, in shard order, in one
// strong single-use read of the key's prefix, for the edge's cap check of a
// key with a lifetime cap; at most keywindow.MaxShards+1 rows, more than a
// key may have. Like ReadKeyWindows it reads the whole prefix, not the
// shards the edge's cached usage_shard_count names (keycap.Check refuses
// any set but exactly 0..n-1), and stays outside any transaction: it takes
// no lock on the row every settle of the key writes. It writes nothing; the
// edge holds nothing on a key. Every column is read nullable, so a row Go
// does not expect is refused by the check rather than failing the read.
func (s *Store) ReadKeyCap(ctx context.Context, keyHash string) ([]keycap.Row, error) {
	if keyHash == "" {
		return nil, errors.New("store: no key hash")
	}
	// Strong: a stale read would miss a settle or a hold Python's own
	// reserve sees.
	ro := s.client.Single()
	defer ro.Close()
	var rows []keycap.Row
	err := ro.ReadWithOptions(ctx, "tr_key_limit", spanner.Key{keyHash}.AsPrefix(), keyCapColumns,
		&spanner.ReadOptions{RequestTag: tag("read-key-cap"), Limit: keywindow.MaxShards + 1}).Do(
		func(r *spanner.Row) error {
			var row keycap.Row
			w := &row.Windows
			if err := r.Columns(&row.Shard, &row.Limit, &row.Usage, &row.BYOKUsage, &row.Reserved, &row.IncludeBYOK,
				&w.DayUsage, &w.DayStart, &w.WeekUsage, &w.WeekStart, &w.MonthUsage, &w.MonthStart,
				&w.DayLimit, &w.WeekLimit, &w.MonthLimit); err != nil {
				return err
			}
			w.Shard = row.Shard
			rows = append(rows, row)
			return nil
		})
	if err != nil {
		return nil, err
	}
	return rows, nil
}
