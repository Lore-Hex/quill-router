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
	var cases []struct{ Name, Payload, Record, Admission string }
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) < 50 {
		t.Fatalf("%d rows", len(cases))
	}
	// The authorize wrote the reservation beside the row, and nothing that
	// changed the row changed it.
	admitted := newSettleBench(t)
	reservation := *admitted.seed(t, "lease-1", cases[0].Record).ReservationID
	for _, c := range cases {
		t.Run(c.Name, func(t *testing.T) {
			// seed would mark what Python did not.
			if marked(c.Payload) != c.Payload || marked(c.Record) != c.Record {
				t.Fatal("Python wrote it with no mark")
			}
			b := newSettleBench(t)
			lease := store.LeaseRef{Workspace: parseVector(t, c.Record).WorkspaceID, LeaseID: "l-1"}
			sealed := sealFor("lease-1", lease) + "|" + c.Admission
			rec := b.seed(t, "lease-1", strings.ReplaceAll(c.Record, "ENVELOPE", sealed))
			b.store.res[reservation] = admitted.store.res[reservation]
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
				r.Payload.StringVal = strings.ReplaceAll(c.Payload, "ENVELOPE", sealed)
				var admitted struct {
					Request *string `json:"gateway_request_id"`
					Mark    *string `json:"lease_mark"`
				}
				if err := json.Unmarshal([]byte(c.Payload), &admitted); err != nil {
					t.Fatal(err)
				}
				r.GatewayRequestID, r.LeaseMark = nullable(admitted.Request), nullable(admitted.Mark)
			})
			if got := b.only(t); got.Unwritable != "" || got.Rows == nil {
				t.Errorf("refused, %s, told %q", got.Unwritable, b.alerts)
			}
		})
	}
}
