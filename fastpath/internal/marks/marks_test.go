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

func TestHasSettlesAndHasHeartbeats(t *testing.T) {
	if SettlesAndHeartbeats != "settle,hb" || StepHeartbeats != 12 {
		t.Fatalf("got mark %q step %d, want %q and 12", SettlesAndHeartbeats, StepHeartbeats, "settle,hb")
	}
	cases := []struct {
		mark       string
		settles    bool
		heartbeats bool
	}{
		{"", false, false},
		{Settles, true, false},
		{SettlesAndHeartbeats, true, true},
		{"other", false, false},
	}
	for _, c := range cases {
		if got := HasSettles(c.mark); got != c.settles {
			t.Errorf("HasSettles(%q) = %v, want %v", c.mark, got, c.settles)
		}
		if got := HasHeartbeats(c.mark); got != c.heartbeats {
			t.Errorf("HasHeartbeats(%q) = %v, want %v", c.mark, got, c.heartbeats)
		}
	}
}

// Step 12's shares are those that Python gives the same ids
// (scripts/fastpath/edge_policy_vectors.py).
func TestHeartbeatSharesArePythons(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "heartbeat_marks_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Steps struct {
			Heartbeats int `json:"heartbeats"`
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
	if file.Steps.Heartbeats != StepHeartbeats {
		t.Fatalf("steps %+v, want heartbeats=%d", file.Steps, StepHeartbeats)
	}
	held, differ := 0, 0
	for _, s := range file.Shares {
		if s.Step != StepHeartbeats {
			t.Fatalf("%s: unexpected step %d, want %d", s.ID, s.Step, StepHeartbeats)
		}
		if got := Share(s.ID, s.Step); got != s.Share || HeldBack(s.ID, s.Step) != (s.Share == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d", s.ID, s.Step, got, HeldBack(s.ID, s.Step), s.Share)
		}
		if s.Share == 0 {
			held++
		}
		if Share(s.ID, StepSettles) != s.Share {
			differ++
		}
	}
	if len(file.Shares) != 250 || held == 0 || differ == 0 {
		t.Fatalf("%d shares, held back %d, differing from step 8 %d", len(file.Shares), held, differ)
	}
}

// Step 14's shares are those that Python gives the same ids
// (scripts/fastpath/edge_policy_vectors.py).
func TestHeartbeatAnswerSharesArePythons(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_policy_heartbeats_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Steps struct {
			HeartbeatAnswers int `json:"heartbeat_answers"`
		} `json:"steps"`
		Shares []struct {
			ID               string `json:"id"`
			HeartbeatAnswers int    `json:"heartbeat_answers"`
		} `json:"shares"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if file.Steps.HeartbeatAnswers != StepHeartbeatAnswers || StepHeartbeatAnswers != 14 {
		t.Fatalf("steps %+v, want heartbeat_answers=%d (14)", file.Steps, StepHeartbeatAnswers)
	}
	held, differ8, differ11, differ12 := 0, 0, 0, 0
	for _, s := range file.Shares {
		got := Share(s.ID, StepHeartbeatAnswers)
		if got != s.HeartbeatAnswers || HeldBack(s.ID, StepHeartbeatAnswers) != (s.HeartbeatAnswers == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d",
				s.ID, StepHeartbeatAnswers, got, HeldBack(s.ID, StepHeartbeatAnswers), s.HeartbeatAnswers)
		}
		if s.HeartbeatAnswers == 0 {
			held++
		}
		if Share(s.ID, StepSettles) != s.HeartbeatAnswers {
			differ8++
		}
		if Share(s.ID, StepAnswers) != s.HeartbeatAnswers {
			differ11++
		}
		if Share(s.ID, StepHeartbeats) != s.HeartbeatAnswers {
			differ12++
		}
	}
	if len(file.Shares) != 250 || held == 0 || differ8 == 0 || differ11 == 0 || differ12 == 0 {
		t.Fatalf("%d shares, held back %d, differ(8=%d 11=%d 12=%d)",
			len(file.Shares), held, differ8, differ11, differ12)
	}
}

// Step 17's shares are those that Python gives the same ids
// (scripts/fastpath/edge_policy_vectors.py).
func TestNotStreamingSharesArePythons(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_policy_not_streaming_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Steps struct {
			NotStreaming int `json:"not_streaming"`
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
	if file.Steps.NotStreaming != StepNotStreaming || StepNotStreaming != 17 {
		t.Fatalf("steps %+v, want not_streaming=%d (17)", file.Steps, StepNotStreaming)
	}
	held, differ8, differ11, differ12 := 0, 0, 0, 0
	for _, s := range file.Shares {
		if s.Step != StepNotStreaming {
			t.Fatalf("%s: unexpected step %d, want %d", s.ID, s.Step, StepNotStreaming)
		}
		if got := Share(s.ID, s.Step); got != s.Share || HeldBack(s.ID, s.Step) != (s.Share == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d",
				s.ID, s.Step, got, HeldBack(s.ID, s.Step), s.Share)
		}
		if s.Share == 0 {
			held++
		}
		if Share(s.ID, StepSettles) != s.Share {
			differ8++
		}
		if Share(s.ID, StepAnswers) != s.Share {
			differ11++
		}
		if Share(s.ID, StepHeartbeats) != s.Share {
			differ12++
		}
	}
	if len(file.Shares) != 250 || held == 0 || differ8 == 0 || differ11 == 0 || differ12 == 0 {
		t.Fatalf("%d shares, held back %d, differ(8=%d 11=%d 12=%d)",
			len(file.Shares), held, differ8, differ11, differ12)
	}
}

// Step 15's shares are those that Python gives the same ids
// (scripts/fastpath/edge_policy_vectors.py).
func TestMessagesSharesArePythons(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_policy_messages_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Steps struct {
			Messages int `json:"messages"`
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
	if file.Steps.Messages != StepMessages || StepMessages != 15 {
		t.Fatalf("steps %+v, want messages=%d (15)", file.Steps, StepMessages)
	}
	held, differ8, differ11, differ12, differ17 := 0, 0, 0, 0, 0
	for _, s := range file.Shares {
		if s.Step != StepMessages {
			t.Fatalf("%s: unexpected step %d, want %d", s.ID, s.Step, StepMessages)
		}
		if got := Share(s.ID, s.Step); got != s.Share || HeldBack(s.ID, s.Step) != (s.Share == 0) {
			t.Errorf("%s at step %d: share %d, held back %v, want share %d",
				s.ID, s.Step, got, HeldBack(s.ID, s.Step), s.Share)
		}
		if s.Share == 0 {
			held++
		}
		if Share(s.ID, StepSettles) != s.Share {
			differ8++
		}
		if Share(s.ID, StepAnswers) != s.Share {
			differ11++
		}
		if Share(s.ID, StepHeartbeats) != s.Share {
			differ12++
		}
		if Share(s.ID, StepNotStreaming) != s.Share {
			differ17++
		}
	}
	if len(file.Shares) != 250 || held == 0 || differ8 == 0 || differ11 == 0 || differ12 == 0 || differ17 == 0 {
		t.Fatalf("%d shares, held back %d, differ(8=%d 11=%d 12=%d 17=%d)",
			len(file.Shares), held, differ8, differ11, differ12, differ17)
	}
}
