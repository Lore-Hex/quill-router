package frontdoor

import (
	"encoding/json"
	"maps"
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
	admitted, another := strings.Repeat("a1", 32), strings.Repeat("b2", 32)
	own := map[string]any{"Admission": admitted, "Lease": "lease-1", "EndOfLife": "2026-10-08T13:00:00.001234Z"}
	if at, err := time.Parse(time.RFC3339Nano, own["EndOfLife"].(string)); err != nil || !at.Equal(ends.Truncate(time.Microsecond)) {
		t.Fatalf("the row ends at %v, its hold at %v", at, ends)
	}
	but := func(member string, value any) map[string]any {
		row := maps.Clone(own)
		row[member] = value
		return row
	}
	// What a row with no mark says.
	unmarked := map[string]any{"Admission": own["Admission"], "Unmarked": true}
	rows := []struct {
		name   string
		sealed string
		row    any
		own    bool
	}{
		{"no row named, as by a router with no marks", admitted, nil, true},
		{"no row named, nor sealed for one", "", nil, true},
		{"an unmarked one's own", admitted, unmarked, true},
		{"another's on an unmarked one", another, unmarked, false},
		{"an unmarked one, sealed for no row", "", unmarked, true},
		{"an unmarked one that says nothing", admitted, map[string]any{"Unmarked": true}, false},
		{"a marked one that says its admission alone", admitted, map[string]any{"Admission": own["Admission"]}, false},
		{"its own", admitted, own, true},
		{"its own, by another clock", admitted, but("EndOfLife", "2026-10-08T14:00:00.001234+01:00"), true},
		{"another's that ends with it", another, own, false},
		{"one sealed for no row", "", own, false},
		{"of a row that does not say, nor the envelope", "", but("Admission", ""), false},
		{"another lease's", admitted, but("Lease", "lease-2"), false},
		{"one that ends at another time", admitted, but("EndOfLife", "2026-10-08T13:00:00.001235Z"), false},
		{"of nothing", admitted, map[string]any{}, false},
	}
	calls := []struct {
		path string
		body map[string]any
	}{
		{"/v1/settle", map[string]any{"Charge": 5, "Full": "e30=", "Money": "e30="}},
		{"/v1/refund", map[string]any{"Money": "e30="}},
		{"/v1/heartbeat", map[string]any{"GatewaySeq": 1, "Hash": "e30=", "Usage": 5, "Running": 5}},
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
					sealed, err := Seal(key, Envelope{Auth: "gwa-1", Workspace: "ws-1", Lease: "lease-1", Owner: "node-b",
						Estimate: 40, Stream: true, EndOfLife: ends, Admission: c.sealed})
					if err != nil {
						t.Fatal(err)
					}
					body := map[string]any{"Envelope": sealed}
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
