package auditor

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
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
	var cases []struct {
		Name, Payload, Record, Admission string
		Columns                          struct {
			ID          string    `json:"authorization_id"`
			Workspace   string    `json:"workspace_id"`
			Key         string    `json:"key_hash"`
			Reservation *string   `json:"reservation_id"`
			Model       string    `json:"model_id"`
			Provider    string    `json:"provider"`
			Usage       string    `json:"usage_type"`
			Estimate    int64     `json:"estimated_microdollars"`
			Created     time.Time `json:"created_at"`
			Settled     bool      `json:"settled"`
			Fingerprint *string   `json:"idempotency_fingerprint"`
			Prices      *string   `json:"pricing_snapshot"`
			Outcome     *string   `json:"finalization_outcome"`
			Cost        *int64    `json:"finalized_cost_microdollars"`
			Request     *string   `json:"gateway_request_id"`
			Boot        *string   `json:"stage_d_boot_kid"`
			Nonce       *string   `json:"invocation_nonce"`
			Generation  *string   `json:"finalized_generation_id"`
			Mark        *string   `json:"lease_mark"`
		}
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) < 50 {
		t.Fatalf("%d rows", len(cases))
	}
	// The authorize wrote the reservation beside the row, and nothing that
	// changed the row changed it.
	admitted := newSettleBench(t)
	reservation := *admitted.seed(t, "lease-1", cases[0].Record).ReservationID
	secondMarked := 0
	for _, c := range cases {
		if c.Columns.Mark != nil && *c.Columns.Mark == marks.SettlesAndHeartbeats {
			secondMarked++
		}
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
				has := c.Columns
				if has.Cost != nil {
					t.Fatal("an open row with a cost")
				}
				*r = store.CompareAuthRow{AuthorizationID: has.ID, WorkspaceID: has.Workspace, KeyHash: has.Key,
					ReservationID: nullable(has.Reservation), LeaseID: r.LeaseID, ModelID: has.Model, Provider: has.Provider,
					UsageType: has.Usage, EstimatedMicrodollars: has.Estimate, CreatedAt: has.Created, Settled: has.Settled,
					IdempotencyFingerprint: nullable(has.Fingerprint), PricingSnapshot: nullable(has.Prices),
					FinalizationOutcome: nullable(has.Outcome), GatewayRequestID: nullable(has.Request),
					StageDBootKid: nullable(has.Boot), InvocationNonce: nullable(has.Nonce),
					FinalizedGenerationID: nullable(has.Generation), LeaseMark: nullable(has.Mark),
					Payload: text(strings.ReplaceAll(c.Payload, "ENVELOPE", sealed))}
			})
			if got := b.only(t); got.Unwritable != "" || got.Rows == nil {
				t.Errorf("refused, %s, told %q", got.Unwritable, b.alerts)
			}
		})
	}
	if secondMarked == 0 {
		t.Fatal("no second-marked case in marked_rows_v1.json")
	}
}
