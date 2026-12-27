package edge

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
)

// TestLinesAreAsTheirReadersHaveThem writes each line of testdata/edge_lines_v1.json
// and holds it to the form there, from which the tests of the alerts' filters and
// of the scripts make theirs: nobody reads the form out of this package's text.
func TestLinesAreAsTheirReadersHaveThem(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_lines_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var want struct {
		HeartbeatDiffers []string `json:"heartbeat_differs"`
		HeartbeatsMinute string   `json:"heartbeats_minute"`
		HeartbeatsTotal  string   `json:"heartbeats_total"`
		SettlesMinute    string   `json:"settles_minute"`
	}
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	same := func(what, got, form string, args ...any) {
		t.Helper()
		if as := fmt.Sprintf(form, args...); got != as {
			t.Errorf("%s:\n got %s\nwant %s", what, got, as)
		}
	}
	at := time.UnixMilli(1798365826123)
	clock := func() time.Time { return at }

	logs := &logLines{}
	s, err := newSettles(SettleConfig{}, clock, logs.logf, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	s.period = settleTally{arrived: 12, answered: 3, wires: map[string]int64{"w": 4},
		ends: map[string]int64{"e": 5, "f": 6}, reasons: map[string]int64{"r": 7}}
	s.flush(false)
	said := logs.with("")
	if len(said) != 2 {
		t.Fatalf("a minute of settles has %d lines: %q", len(said), said)
	}
	same("a minute of settles", said[0], want.SettlesMinute, 12, 3, `{"w":4}`, `{"e":5,"f":6}`, `{"r":7}`)

	var differs []string
	h, err := newHeartbeats(HeartbeatConfig{LogDiff: func(line string) { differs = append(differs, line) }}, clock, logs.logf, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	h.process = "00112233445566aa"
	h.totals, h.heldBack = map[string]int64{"arrived": 21, "e": 9}, map[string]int64{"e": 8}
	// A minute's own two, and the process's last two, as the journal gets them.
	pair := func(which string, last int, write func()) {
		t.Helper()
		h.period = heartbeatTally{arrived: 12, answered: 3, ends: map[string]int64{"e": 5, "f": 6},
			diffs: map[string]int64{"d": 4}, reasons: map[string]int64{"r": 7}}
		before := len(logs.with(""))
		write()
		said := logs.with("")[before:]
		if len(said) != 2 {
			t.Fatalf("%s of heartbeats has %d lines: %q", which, len(said), said)
		}
		same(which+" of heartbeats", said[0], want.HeartbeatsMinute, 12, 3, `{"e":5,"f":6}`, `{"d":4}`, `{"r":7}`)
		same(which+"'s totals", said[1], want.HeartbeatsTotal, h.process, last, at.UnixMilli(), `{"arrived":21,"e":9}`, `{"e":8}`)
	}
	pair("a minute", 0, func() { h.flush(false) })

	h.logDiff("gwa-1", 2, hbDiffCapMicro, edgeheartbeat.Verdict{Status: http.StatusConflict, Reason: "stale_seq"},
		pyHBAnswer{status: http.StatusBadRequest, reason: "said"}, "cafe", false)
	h.logOwnerDiff("gwa-3", 4, edgeheartbeat.Verdict{Status: http.StatusOK, Accepted: true},
		frontdoor.HeartbeatAnswer{Status: "odd", Hold: &frontdoor.HeartbeatHold{Before: 5, Rule: "rule"}}, "beef")
	// The last lines come after every one before them.
	pair("the end", 1, func() { <-h.enqueueFinal(context.Background()) })
	if len(differs) != 2 || len(want.HeartbeatDiffers) != 2 {
		t.Fatalf("differences have %d lines: %q", len(differs), differs)
	}
	same("a difference from Python", differs[0], want.HeartbeatDiffers[0], "gwa-1", 2, "cap_micro", 409, "stale_seq", 400, "said", "cafe")
	same("a difference from the owner", differs[1], want.HeartbeatDiffers[1], "gwa-3", 4, "owner_answer", 200, "odd", "beef", "5", "rule")

}
