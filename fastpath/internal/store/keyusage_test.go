package store

import (
	"context"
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
		KeyHash string          `json:"key_hash"`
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
	n := 0
	for _, byok := range []bool{false, true} {
		statements := vectors.Credits
		if byok {
			statements = vectors.BYOK
		}
		for _, start := range starts {
			for name, more := range map[string]map[string]any{
				"all": nil, "excluded": {"include_byok": false}, "held_below_nought": {"reserved": int64(-1)},
				"another_day": {"day_start": at(day.Add(-24 * time.Hour))}, "no_month": {"month_start": spanner.NullTime{}},
			} {
				row := keyRow(vectors.KeyHash, 0, start, more)
				apply(t, ours, row)
				apply(t, theirs, row)
				var missed []usageRow
				if _, err := ours.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					var err error
					missed, err = addUsage(ctx, txn, map[usageRow]int64{{vectors.KeyHash, 0, byok}: vectors.Micro}, vectors.Now)
					return err
				}); err != nil {
					t.Fatal(err)
				}
				booked := run(t, theirs, statements[0].with(t, nil))[0] == 1 || run(t, theirs, statements[1].with(t, nil))[0] == 1
				if booked != (len(missed) == 0) || booked == (name == "held_below_nought") {
					t.Errorf("byok=%v from %v, %s: Python booked is %v, missed %v", byok, start, name, booked, missed)
				}
				same(t, wrote(t, ours), wrote(t, theirs))
				if t.Failed() {
					t.Fatalf("byok=%v from %v, %s", byok, start, name)
				}
				n++
			}
		}
	}
	if n != 80 {
		t.Fatalf("%d rows tried", n)
	}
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
