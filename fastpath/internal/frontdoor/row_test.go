package frontdoor

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// TestAnEnvelopeOnAnotherRequestsRowIsInvalid: a caller that names the row it
// read an envelope off is answered only if the envelope is that row's, and
// otherwise no owner is asked, nothing is published and the store is not read.
// One that names none is answered as before.
func TestAnEnvelopeOnAnotherRequestsRowIsInvalid(t *testing.T) {
	ends := start.Add(time.Hour + 1234567*time.Nanosecond)
	own := map[string]any{"Workspace": "ws-1", "Lease": "lease-1", "EndOfLife": "2026-10-08T13:00:00.001234Z"}
	if at, err := time.Parse(time.RFC3339Nano, own["EndOfLife"].(string)); err != nil || !at.Equal(ends.Truncate(time.Microsecond)) {
		t.Fatalf("the row ends at %v, its hold at %v", at, ends)
	}
	but := func(member string, value any) map[string]any {
		row := map[string]any{}
		for k, v := range own {
			row[k] = v
		}
		row[member] = value
		return row
	}
	rows := []struct {
		name string
		row  any
		own  bool
	}{
		{"no row named", nil, true},
		{"its own", own, true},
		{"its own, by another clock", but("EndOfLife", "2026-10-08T14:00:00.001234+01:00"), true},
		{"another workspace's", but("Workspace", "ws-2"), false},
		{"another lease's", but("Lease", "lease-2"), false},
		{"another hold's of that lease", but("EndOfLife", "2026-10-08T13:00:00.001235Z"), false},
		{"of nothing", map[string]any{}, false},
	}
	calls := []struct {
		path string
		body map[string]any
	}{
		{"/v1/settle", map[string]any{"Charge": 5, "Full": "e30=", "Money": "e30="}},
		{"/v1/refund", map[string]any{"Money": "e30="}},
		{"/v1/disposition", map[string]any{}},
		{"/v1/disposition", map[string]any{"Decided": true}},
	}
	for _, call := range calls {
		for _, c := range rows {
			t.Run(call.path+" "+c.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					f := newDoor(t, 1)
					f.owners.decided = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 5}
					f.store.disposition = store.Disposition{Outcome: "pending", From: "nowhere"}
					body := map[string]any{"Envelope": sealedUntil(t, "node-b", "lease-1", "gwa-1", ends)}
					for k, v := range call.body {
						body[k] = v
					}
					if c.row != nil {
						body["Row"] = c.row
					}
					sent, err := json.Marshal(body)
					if err != nil {
						t.Fatal(err)
					}
					got := posted(t, Handler(f.door, nil), call.path, string(sent))
					if refused := strings.Contains(got, `"Status":"invalid"`); refused == c.own || c.own == (len(f.ev.all()) == 0) {
						t.Fatalf("%s: answered %s after %v", sent, got, f.ev.all())
					}
				})
			})
		}
	}
}
