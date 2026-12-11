package keycap

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"
)

// The vectors are what Python's own reserve statement answers
// (scripts/fastpath/key_cap_vectors.py, held fresh by
// tests/test_fastpath_key_cap_vectors.py).
type vectorFile struct {
	Factor    int64 `json:"factor"`
	MaxShards int   `json:"max_shards"`
	// ReserveStatement is the text of Python's reserve statement
	// (storage_gcp_counter_dml.reserve_key_statement) as the generator ran
	// it.
	ReserveStatement string         `json:"reserve_statement"`
	Decide           []decideVector `json:"decide"`
}

type vectorRow struct {
	Shard       int64  `json:"shard"`
	Limit       *int64 `json:"limit_micro"`
	Usage       *int64 `json:"usage"`
	BYOKUsage   *int64 `json:"byok_usage"`
	Reserved    *int64 `json:"reserved"`
	IncludeBYOK *bool  `json:"include_byok"`
}

type decideVector struct {
	Name   string      `json:"name"`
	Labels []string    `json:"labels"`
	Limit  json.Number `json:"limit"`
	Shards int         `json:"usage_shard_count"`
	Rows   []vectorRow `json:"rows"`
	Hold   int64       `json:"hold"`
	// Pending is the edge's alone: what the answering node answered on the
	// key lately. Python has no counterpart; the generator picks it.
	Pending int64 `json:"pending"`
	Python  struct {
		// Each is a list of Python's answers, one a shard, or the string
		// "not_run" where a sum leaves int64: for the hold, for Factor
		// holds, and for Factor holds and the pending sum.
		Reserve json.RawMessage `json:"reserve"`
		Tenfold json.RawMessage `json:"tenfold"`
		Need    json.RawMessage `json:"need"`
	} `json:"python"`
	Edge string `json:"edge"`
}

func loadVectors(t *testing.T) vectorFile {
	t.Helper()
	text, err := os.ReadFile(filepath.Join("..", "..", "testdata", "key_cap_vectors_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var v vectorFile
	if err := json.Unmarshal(text, &v); err != nil {
		t.Fatal(err)
	}
	return v
}

func nullInt(p *int64) spanner.NullInt64 {
	if p == nil {
		return spanner.NullInt64{}
	}
	return spanner.NullInt64{Int64: *p, Valid: true}
}

func (r vectorRow) row() Row {
	out := Row{Shard: r.Shard, Limit: nullInt(r.Limit), Usage: nullInt(r.Usage), BYOKUsage: nullInt(r.BYOKUsage),
		Reserved: nullInt(r.Reserved)}
	if r.IncludeBYOK != nil {
		out.IncludeBYOK = spanner.NullBool{Bool: *r.IncludeBYOK, Valid: true}
	}
	return out
}

// answers is one of python's per-shard lists, nil for "not_run".
func answers(t *testing.T, raw json.RawMessage) []string {
	t.Helper()
	var list []string
	if json.Unmarshal(raw, &list) == nil {
		return list
	}
	var word string
	if err := json.Unmarshal(raw, &word); err != nil || word != "not_run" {
		t.Fatalf("python's answers %s", raw)
	}
	return nil
}

func allAccepted(list []string) bool {
	return len(list) > 0 && !slices.ContainsFunc(list, func(a string) bool { return a != "accepted" })
}

// TestTheConstantsAreTheVectors: the factor and the shard bound the
// generator states are the package's.
func TestTheConstantsAreTheVectors(t *testing.T) {
	v := loadVectors(t)
	if v.Factor != Factor || v.MaxShards != MaxShards {
		t.Fatalf("the vectors say factor %d and %d shards; the package %d and %d", v.Factor, v.MaxShards, Factor,
			MaxShards)
	}
	// The statement the package's arithmetic is a port of.
	if !strings.Contains(v.ReserveStatement,
		"(limit_micro - usage - IF(include_byok, byok_usage, 0) - reserved) >= @est") ||
		!strings.Contains(v.ReserveStatement, "limit_micro IS NOT NULL") ||
		!strings.Contains(v.ReserveStatement, "(@is_byok = FALSE OR include_byok = TRUE)") {
		t.Fatalf("Python's reserve statement is not the one this package ports: %q", v.ReserveStatement)
	}
}

// TestCheckIsTheVectors: on every case Check's outcome is the vector's
// (the edge's own rules), and its admit is Python's: the edge admits exactly
// when Python's own reserve statement takes Factor holds, and the case's
// pending sum on top, from every row of the key, and never a request whose
// own hold Python's statement would refuse on any row. Where Go decides, its
// room is against that same statement: at least Need on an admit, below
// Factor holds on a near, and between the two on a busy.
func TestCheckIsTheVectors(t *testing.T) {
	v := loadVectors(t)
	if len(v.Decide) < 300 {
		t.Fatalf("only %d cases", len(v.Decide))
	}
	outcomes := map[string]int{}
	for _, c := range v.Decide {
		limit, err := c.Limit.Int64()
		if err != nil {
			// A cap the edge never holds (gwstate reads an int64).
			limit = -1
		}
		rows := make([]Row, len(c.Rows))
		for i, r := range c.Rows {
			rows[i] = r.row()
		}
		got := Check(limit, c.Shards, rows, c.Hold, c.Pending)
		outcome := "admit"
		if !got.Admit() {
			outcome = "pass:" + got.Pass
		}
		outcomes[outcome]++
		if outcome != c.Edge {
			t.Errorf("%s: %s (room %d, need %d), want %s", c.Name, outcome, got.Room, got.Need, c.Edge)
			continue
		}
		reserve, tenfold, need := answers(t, c.Python.Reserve), answers(t, c.Python.Tenfold), answers(t, c.Python.Need)
		if got.Admit() {
			if !allAccepted(need) || !allAccepted(tenfold) || !allAccepted(reserve) {
				t.Errorf("%s: Go admits; Python's reserve %v, tenfold %v, need %v", c.Name, reserve, tenfold, need)
			}
			if got.Room < got.Need || got.Need != c.Hold*Factor+c.Pending || got.Pending != c.Pending {
				t.Errorf("%s: admitted with room %d for need %d", c.Name, got.Room, got.Need)
			}
		}
		if got.Pass == PassNear {
			if allAccepted(tenfold) {
				t.Errorf("%s: Go passes near; Python's statement takes ten holds from every row", c.Name)
			}
			if !got.Decided || got.Room >= c.Hold*Factor {
				t.Errorf("%s: near with room %d for ten holds of %d", c.Name, got.Room, c.Hold)
			}
		}
		if got.Pass == PassBusy {
			if !allAccepted(tenfold) || allAccepted(need) || c.Pending <= 0 {
				t.Errorf("%s: Go passes busy with %d pending; Python's statement: tenfold %v, need %v", c.Name,
					c.Pending, tenfold, need)
			}
			if !got.Decided || got.Room < c.Hold*Factor || got.Room >= got.Need {
				t.Errorf("%s: busy with room %d for need %d", c.Name, got.Room, got.Need)
			}
		}
		if got.Pass != "" && got.Pass != PassNear && got.Pass != PassBusy && got.Decided {
			t.Errorf("%s: %s with a room computed", c.Name, got.Pass)
		}
	}
	for _, want := range []string{"admit", "pass:" + PassNear, "pass:" + PassBusy, "pass:" + PassRows,
		"pass:" + PassConfigDrift, "pass:" + PassOverflow} {
		if outcomes[want] == 0 {
			t.Errorf("no case came to %s: %v", want, outcomes)
		}
	}
}
