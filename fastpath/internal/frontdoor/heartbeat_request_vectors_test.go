package frontdoor

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// TestAGatewaysHeartbeatReachesItsOwnerAsSent: the bodies are what the
// gateway's Python sends (scripts/fastpath/heartbeat_fields_vectors.py), and
// each case says what the owner must receive. Python never opens an envelope,
// so the file has a word in its place.
func TestAGatewaysHeartbeatReachesItsOwnerAsSent(t *testing.T) {
	bubble.Test(t, testAGatewaysHeartbeatReachesItsOwnerAsSent)
}

func testAGatewaysHeartbeatReachesItsOwnerAsSent(t *testing.T) {
	raw, err := os.ReadFile("../../testdata/heartbeat_fields_requests_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Body string
		Owner      json.RawMessage
	}
	if err := json.Unmarshal(raw, &cases); err != nil || len(cases) == 0 {
		t.Fatalf("%d cases, %v", len(cases), err)
	}
	for _, tc := range cases {
		env, sealed := envelope(t)
		var want OwnerHeartbeat
		if err := readOne(bytes.NewReader(tc.Owner), &want); err != nil {
			t.Fatalf("%s: %v", tc.Name, err)
		}
		want.Lease, want.Auth = env.Lease, env.Auth

		f := newDoor(t, 1)
		f.owners.heartbeat = HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}
		body := strings.NewReader(strings.Replace(tc.Body, "ENVELOPE", sealed, 1))
		w := httptest.NewRecorder()
		Handler(f.door, nil).ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/v1/heartbeat", body))
		if w.Code != http.StatusOK || !reflect.DeepEqual(f.owners.heartbeats, []OwnerHeartbeat{want}) {
			t.Errorf("%s: answered %d %s; the owner received\n%s\nwant\n%s", tc.Name, w.Code, w.Body,
				mustJSON(t, f.owners.heartbeats), mustJSON(t, want))
		}
	}
}
