package marks

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The shares are those that Python gives the same ids
// (scripts/fastpath/edge_policy_vectors.py).
func TestSharesArePythons(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "settle_marks_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Shares []struct {
			ID    string `json:"id"`
			Step  int    `json:"step"`
			Share int    `json:"share"`
		} `json:"shares"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	held := map[int]int{}
	for _, s := range file.Shares {
		if got := Share(s.ID, s.Step); got != s.Share || HeldBack(s.ID, s.Step) != (s.Share == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d", s.ID, s.Step, got, HeldBack(s.ID, s.Step), s.Share)
		}
		if s.Share == 0 {
			held[s.Step]++
		}
	}
	if len(file.Shares) != 500 || held[StepSettles] == 0 {
		t.Fatalf("%d shares, held back by step %v", len(file.Shares), held)
	}
}
