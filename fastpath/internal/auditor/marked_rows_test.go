package auditor

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Python asks the lease by a marked row that it takes, and the lease charges the
// settle before the writer holds its record to the row: whatever Python takes is
// written (section 4.4). The rows are scripts/fastpath/marked_row_vectors.py's.
func TestSettleWriterWritesWhatPythonTakes(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", "marked_rows_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct{ Name, Payload, Record string }
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) < 50 {
		t.Fatalf("%d rows", len(cases))
	}
	for _, c := range cases {
		t.Run(c.Name, func(t *testing.T) {
			b := newSettleBench(t)
			rec := b.seed(t, "lease-1", c.Record)
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
				lease := store.LeaseRef{Workspace: r.WorkspaceID, LeaseID: r.LeaseID.StringVal}
				r.Payload.StringVal = strings.ReplaceAll(c.Payload, "ENVELOPE", sealFor("lease-1", lease))
				var admitted struct {
					Request *string `json:"gateway_request_id"`
				}
				if err := json.Unmarshal([]byte(c.Payload), &admitted); err != nil {
					t.Fatal(err)
				}
				r.GatewayRequestID = nullable(admitted.Request)
			})
			if got := b.only(t); got.Unwritable != "" || got.Rows == nil {
				t.Errorf("refused, %s, told %q", got.Unwritable, b.alerts)
			}
		})
	}
}
