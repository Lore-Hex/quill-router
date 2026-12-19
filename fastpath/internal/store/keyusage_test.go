package store

import (
	"context"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// The statements give a key's row usage and nothing else, its limits least of
// all: tests/test_key_limit_writer_inventory.py lists who may write those.
func TestBookUsageSQLGivesUsageAlone(t *testing.T) {
	given := regexp.MustCompile(`(\w+) = `)
	windows := []string{"day_usage", "week_usage", "month_usage"}
	for _, byok := range []bool{false, true} {
		for _, current := range []bool{false, true} {
			want := append([]string{"usage"}, windows...)
			if byok {
				want[0] = "byok_usage"
			}
			if !current {
				want = append(want, "day_start", "week_start", "month_start")
			}
			sql := bookUsageSQL(byok, current)
			set, where, _ := strings.Cut(strings.TrimPrefix(sql, "@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_key_limit SET "), " WHERE ")
			var got []string
			for _, m := range given.FindAllStringSubmatch(set, -1) {
				got = append(got, m[1])
			}
			slices.Sort(got)
			slices.Sort(want)
			if !slices.Equal(got, want) || strings.Contains(where, " SET ") || strings.Contains(sql, ";") {
				t.Errorf("byok=%v current=%v gives %v, want %v: %s", byok, current, got, want, sql)
			}
		}
	}
}

// Every usage of a key's row books what Python's two statements book, whatever
// the row's windows are.
func TestAddUsageBooksWhatPythonBooks(t *testing.T) {
	var vectors struct {
		Now     time.Time       `json:"now"`
		Micro   int64           `json:"micro"`
		Credits []sentStatement `json:"credits"`
		BYOK    []sentStatement `json:"byok"`
	}
	readVectors(t, "key_usage_v1.json", &vectors)
	_, ours := isolatedCompareStore(t)
	_, theirs := isolatedCompareStore(t)
	day, week, month := keywindow.Floors(vectors.Now)
	at := func(t time.Time) spanner.NullTime { return spanner.NullTime{Time: t, Valid: true} }
	starts := []spanner.NullTime{{}, at(month.Add(-time.Microsecond)), at(month), at(week.Add(-time.Microsecond)), at(week),
		at(day.Add(-time.Microsecond)), at(day), at(vectors.Now.Add(48 * time.Hour))}
	var rows []*spanner.Mutation
	var python []spanner.Statement
	var order []usageRow
	usage := map[usageRow]int64{}
	waits := map[usageRow]bool{}
	for _, byok := range []bool{false, true} {
		statements := vectors.Credits
		if byok {
			statements = vectors.BYOK
		}
		for i, start := range starts {
			for name, more := range map[string]map[string]any{
				"all": nil, "excluded": {"include_byok": false}, "held_below_nought": {"reserved": int64(-1)},
				"another_day": {"day_start": at(day.Add(-24 * time.Hour))}, "no_month": {"month_start": spanner.NullTime{}},
			} {
				r := usageRow{keyShard{fmt.Sprintf("key byok=%v start=%d %s", byok, i, name), 0}, byok}
				rows = append(rows, keyRow(r.keyHash, 0, start, more))
				order = append(order, r)
				usage[r], waits[r] = vectors.Micro, name == "held_below_nought"
				for _, s := range statements {
					python = append(python, s.with(t, map[string]any{"kh": r.keyHash}))
				}
			}
		}
	}
	if len(order) != 80 || len(python) != 160 || python[0].Params["kh"] != order[0].keyHash {
		t.Fatalf("%d rows, and %d statements of %v", len(order), len(python), python[0].Params)
	}
	apply(t, ours, rows...)
	apply(t, theirs, rows...)
	var missed []usageRow
	if _, err := ours.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		var err error
		missed, err = addUsage(ctx, txn, usage, func(string) time.Time { return vectors.Now })
		return err
	}); err != nil {
		t.Fatal(err)
	}
	for i, r := range order {
		// Python sends the second statement only if the first found no row.
		booked := run(t, theirs, python[2*i])[0] == 1 || run(t, theirs, python[2*i+1])[0] == 1
		if booked == slices.Contains(missed, r) || booked == waits[r] {
			t.Errorf("%s: Python booked is %v, and ours missed %v", r.keyHash, booked, missed)
		}
	}
	same(t, wrote(t, ours), wrote(t, theirs))
}

func TestKeyUsageShardIsPythons(t *testing.T) {
	var vectors struct {
		Shards []struct {
			AuthorizationID string `json:"authorization_id"`
			Shards          int64  `json:"shards"`
			Shard           int64  `json:"shard"`
		} `json:"shards"`
	}
	readVectors(t, "key_usage_v1.json", &vectors)
	if len(vectors.Shards) != 15 {
		t.Fatalf("%d shards to check", len(vectors.Shards))
	}
	for _, v := range vectors.Shards {
		if got, err := KeyUsageShard(v.AuthorizationID, v.Shards); err != nil || got != v.Shard {
			t.Errorf("%s of %d: %d, %v, want %d", v.AuthorizationID, v.Shards, got, err, v.Shard)
		}
	}
	for _, shards := range []int64{-1, 0, keywindow.MaxShards + 1} {
		if got, err := KeyUsageShard("a", shards); err == nil {
			t.Errorf("of %d shards: %d", shards, got)
		}
	}
}

// A key's count is read as Python reads it, and one that Python would refuse,
// or a key that is gone, has one shard.
func TestReadKeyUsageShards(t *testing.T) {
	s, db := isolatedCompareStore(t)
	want := map[string]int64{"deleted": 1}
	for body, shards := range map[string]int64{
		`{}`: 1, `{"usage_shard_count":null}`: 1, `{"usage_shard_count":1}`: 1, `{"usage_shard_count":16}`: 16, `{"usage_shard_count":64}`: 64,
		`{"usage_shard_count":65}`: 1, `{"usage_shard_count":0}`: 1, `{"usage_shard_count":-2}`: 1, `{"usage_shard_count":true}`: 1,
		`{"usage_shard_count":4,"budget_strict":true}`: 1, `{"usage_shard_count":4,"budget_strict":false}`: 4, `no JSON`: 1,
		`{"usage_shard_count":4,"budget_strict":"yes"}`: 1,
		`{"usage_shard_count":"16"}`:                    16, `{"usage_shard_count":" 16 "}`: 16, `{"usage_shard_count":"16.0"}`: 1, `{"usage_shard_count":""}`: 1,
		`{"usage_shard_count":16.0}`: 16, `{"usage_shard_count":3.9}`: 3, `{"usage_shard_count":64.5}`: 64, `{"usage_shard_count":0.9}`: 1,
		`{"usage_shard_count":1e300}`: 1, `{"usage_shard_count":[4]}`: 1,
	} {
		key := fmt.Sprintf("key %d", len(want))
		want[key] = shards
		apply(t, db, spanner.InsertMap("tr_entities", map[string]any{"kind": "api_key", "id": key, "body": body,
			"updated_at": spanner.CommitTimestamp}))
	}
	// Another kind of entity under the deleted key's id is not it.
	apply(t, db, spanner.InsertMap("tr_entities", map[string]any{"kind": "workspace", "id": "deleted", "body": `{"usage_shard_count":8}`,
		"updated_at": spanner.CommitTimestamp}))
	keys := slices.Sorted(maps.Keys(want))
	got, err := s.ReadKeyUsageShards(context.Background(), append(keys, keys[0]))
	if err != nil || !maps.Equal(got, want) {
		t.Errorf("%v, %v, want %v", got, err, want)
	}
	if got, err := s.ReadKeyUsageShards(context.Background(), nil); err != nil || len(got) != 0 {
		t.Errorf("of no keys: %v, %v", got, err)
	}
}
