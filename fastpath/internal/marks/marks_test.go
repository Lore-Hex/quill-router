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
		Steps struct {
			Settles int `json:"settles"`
			Answers int `json:"answers"`
		} `json:"steps"`
		Shares []struct {
			ID    string `json:"id"`
			Step  int    `json:"step"`
			Share int    `json:"share"`
		} `json:"shares"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if file.Steps.Settles != StepSettles || file.Steps.Answers != StepAnswers {
		t.Fatalf("steps %+v, want settles=%d answers=%d", file.Steps, StepSettles, StepAnswers)
	}
	held := map[int]int{}
	count := map[int]int{}
	byID := map[string]map[int]int{}
	for _, s := range file.Shares {
		if got := Share(s.ID, s.Step); got != s.Share || HeldBack(s.ID, s.Step) != (s.Share == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d", s.ID, s.Step, got, HeldBack(s.ID, s.Step), s.Share)
		}
		count[s.Step]++
		if s.Share == 0 {
			held[s.Step]++
		}
		if byID[s.ID] == nil {
			byID[s.ID] = map[int]int{}
		}
		byID[s.ID][s.Step] = s.Share
	}
	differ := 0
	for _, steps := range byID {
		if steps[StepSettles] != steps[StepAnswers] {
			differ++
		}
	}
	if len(file.Shares) != 500 || count[StepSettles] != 250 || count[StepAnswers] != 250 ||
		held[StepSettles] == 0 || held[StepAnswers] == 0 || differ == 0 {
		t.Fatalf("%d shares, counts %v, held back %v, differing ids %d", len(file.Shares), count, held, differ)
	}
}
