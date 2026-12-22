package edgeheartbeat

import (
	"encoding/json"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

type vectorFile struct {
	Generator    string        `json:"generator"`
	HashCases    []hashCase    `json:"hash_cases"`
	VerdictCases []verdictCase `json:"verdict_cases"`
	PureCases    []pureCase    `json:"pure_cases"`
}

type hashCase struct {
	Name               string            `json:"name"`
	WireJSON           string            `json:"wire_json"`
	Accept             bool              `json:"accept"`
	AuthorizationID    string            `json:"authorization_id"`
	SelectedEndpointID string            `json:"selected_endpoint_id"`
	CanonicalJSON      string            `json:"canonical_json"`
	SHA256             string            `json:"sha256"`
	CanonicalCounts    map[string]string `json:"canonical_counts"`
}

type catalogEndpointVector struct {
	ID       string `json:"id"`
	Provider string `json:"provider"`
	ModelID  string `json:"model_id"`
}

type rowVector struct {
	AuthorizationID           string  `json:"authorization_id"`
	WorkspaceID               string  `json:"workspace_id"`
	KeyHash                   string  `json:"key_hash"`
	ReservationID             *string `json:"reservation_id"`
	ModelID                   string  `json:"model_id"`
	Provider                  string  `json:"provider"`
	UsageType                 string  `json:"usage_type"`
	EstimatedMicrodollars     int64   `json:"estimated_microdollars"`
	Settled                   bool    `json:"settled"`
	CreatedAt                 string  `json:"created_at"`
	Payload                   *string `json:"payload"`
	IdempotencyFingerprint    *string `json:"idempotency_fingerprint"`
	FinalizationOutcome       *string `json:"finalization_outcome"`
	FinalizedCostMicrodollars *int64  `json:"finalized_cost_microdollars"`
	StartedAt                 *string `json:"started_at"`
	HeartbeatSeq              *int64  `json:"heartbeat_seq"`
	HeartbeatAt               *string `json:"heartbeat_at"`
	HeartbeatHash             *string `json:"heartbeat_hash"`
	SelectedEndpointID        *string `json:"selected_endpoint_id"`
	DeliveredUsage            *string `json:"delivered_usage"`
	PricingSnapshot           *string `json:"pricing_snapshot"`
	StageDBootKid             *string `json:"stage_d_boot_kid"`
	InvocationNonce           *string `json:"invocation_nonce"`
	GatewayRequestID          *string `json:"gateway_request_id"`
	ZeroReapAt                *string `json:"zero_reap_at"`
	FinalizedGenerationID     *string `json:"finalized_generation_id"`
	LeaseMark                 *string `json:"lease_mark"`
	LeaseID                   *string `json:"lease_id"`
}

func (r *rowVector) toSettleRow(t *testing.T) store.SettleRow {
	t.Helper()
	nullStr := func(p *string) spanner.NullString {
		if p == nil {
			return spanner.NullString{}
		}
		return spanner.NullString{StringVal: *p, Valid: true}
	}
	nullInt := func(p *int64) spanner.NullInt64 {
		if p == nil {
			return spanner.NullInt64{}
		}
		return spanner.NullInt64{Int64: *p, Valid: true}
	}
	nullTime := func(p *string) spanner.NullTime {
		if p == nil {
			return spanner.NullTime{}
		}
		ts, err := time.Parse(time.RFC3339Nano, *p)
		if err != nil {
			t.Fatalf("parse timestamp %q: %v", *p, err)
		}
		return spanner.NullTime{Time: ts.UTC(), Valid: true}
	}
	created, err := time.Parse(time.RFC3339Nano, r.CreatedAt)
	if err != nil {
		t.Fatalf("parse created_at %q: %v", r.CreatedAt, err)
	}
	return store.SettleRow{
		AuthorizationID:           r.AuthorizationID,
		WorkspaceID:               r.WorkspaceID,
		KeyHash:                   r.KeyHash,
		ReservationID:             nullStr(r.ReservationID),
		ModelID:                   r.ModelID,
		Provider:                  r.Provider,
		UsageType:                 r.UsageType,
		EstimatedMicrodollars:     r.EstimatedMicrodollars,
		Settled:                   r.Settled,
		CreatedAt:                 created.UTC(),
		Payload:                   nullStr(r.Payload),
		IdempotencyFingerprint:    nullStr(r.IdempotencyFingerprint),
		FinalizationOutcome:       nullStr(r.FinalizationOutcome),
		FinalizedCostMicrodollars: nullInt(r.FinalizedCostMicrodollars),
		StartedAt:                 nullTime(r.StartedAt),
		HeartbeatSeq:              nullInt(r.HeartbeatSeq),
		HeartbeatAt:               nullTime(r.HeartbeatAt),
		HeartbeatHash:             nullStr(r.HeartbeatHash),
		SelectedEndpointID:        nullStr(r.SelectedEndpointID),
		DeliveredUsage:            nullStr(r.DeliveredUsage),
		PricingSnapshot:           nullStr(r.PricingSnapshot),
		StageDBootKid:             nullStr(r.StageDBootKid),
		InvocationNonce:           nullStr(r.InvocationNonce),
		GatewayRequestID:          nullStr(r.GatewayRequestID),
		ZeroReapAt:                nullTime(r.ZeroReapAt),
		FinalizedGenerationID:     nullStr(r.FinalizedGenerationID),
		LeaseMark:                 nullStr(r.LeaseMark),
		LeaseID:                   nullStr(r.LeaseID),
	}
}

type bootVector struct {
	State string `json:"state"`
	Kid   string `json:"kid"`
}

func (b bootVector) toBootCheck(t *testing.T) BootCheck {
	t.Helper()
	switch b.State {
	case "verified":
		return BootCheck{State: BootVerified, Kid: b.Kid}
	case "absent":
		return BootCheck{State: BootAbsent, Kid: b.Kid}
	case "invalid":
		return BootCheck{State: BootInvalid, Kid: b.Kid}
	case "unread":
		return BootCheck{State: BootUnread, Kid: b.Kid}
	case "unchecked":
		return BootCheck{State: BootUnchecked, Kid: b.Kid}
	default:
		t.Fatalf("unknown boot state %q", b.State)
		return BootCheck{}
	}
}

type verdictExpect struct {
	Accepted       bool        `json:"accepted"`
	Status         int         `json:"status"`
	Reason         string      `json:"reason"`
	RefusalBy      string      `json:"refusal_by"`
	CanonicalHash  string      `json:"canonical_hash"`
	Seq            int64       `json:"seq"`
	CapMicro       int64       `json:"cap_micro"`
	RunningMicro   json.Number `json:"running_micro"`
	ClampedRunning int64       `json:"clamped_running"`
}

type verdictCase struct {
	Name             string                  `json:"name"`
	CatalogEndpoints []catalogEndpointVector `json:"catalog_endpoints"`
	HeartbeatEnabled bool                    `json:"heartbeat_enabled"`
	TypedRecords     bool                    `json:"typed_records"`
	RowFound         bool                    `json:"row_found"`
	Row              *rowVector              `json:"row"`
	RequestBody      string                  `json:"request_body"`
	Boot             bootVector              `json:"boot"`
	Expect           verdictExpect           `json:"expect"`
}

type pureRowVector struct {
	Provider              string   `json:"provider"`
	ModelID               string   `json:"model_id"`
	EstimatedMicrodollars int64    `json:"estimated_microdollars"`
	Settled               bool     `json:"settled"`
	PricingSnapshot       *string  `json:"pricing_snapshot"`
	StageDReason          string   `json:"stage_d_reason"`
	StageDPromptTokens    *int64   `json:"stage_d_prompt_tokens"`
	StageDMaxOutputTokens *int64   `json:"stage_d_max_output_tokens"`
	ReceiptFeeBasisPoints int64    `json:"receipt_fee_basis_points"`
	AppMarkupBasisPoints  int64    `json:"app_markup_basis_points"`
	EndpointID            string   `json:"endpoint_id"`
	CandidateEndpointIDs  []string `json:"candidate_endpoint_ids"`
	CandidateModelIDs     []string `json:"candidate_model_ids"`
}

type pureExpect struct {
	Accepted       bool        `json:"accepted"`
	Reason         string      `json:"reason"`
	CapMicro       int64       `json:"cap_micro"`
	RunningMicro   json.Number `json:"running_micro"`
	ClampedRunning int64       `json:"clamped_running"`
}

type pureCase struct {
	Name               string                  `json:"name"`
	CatalogEndpoints   []catalogEndpointVector `json:"catalog_endpoints"`
	Row                pureRowVector           `json:"row"`
	Seq                json.Number             `json:"seq"`
	SelectedEndpointID string                  `json:"selected_endpoint_id"`
	Stream             bool                    `json:"stream"`
	Usage              map[string]int64        `json:"usage"`
	Expect             pureExpect              `json:"expect"`
}

func loadVectors(t *testing.T) vectorFile {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_heartbeats_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var f vectorFile
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.UseNumber()
	dec.DisallowUnknownFields()
	if err := dec.Decode(&f); err != nil {
		t.Fatal(err)
	}
	return f
}

func TestCanonicalHashVectors(t *testing.T) {
	f := loadVectors(t)
	if len(f.HashCases) < 40 {
		t.Fatalf("expected at least 40 hash cases, got %d", len(f.HashCases))
	}
	accepted, rejected := 0, 0
	for _, c := range f.HashCases {
		t.Run(c.Name, func(t *testing.T) {
			req, err := ParseRequest([]byte(c.WireJSON))
			if (err == nil) != c.Accept {
				t.Fatalf("ParseRequest accept=%v (err=%v), want %v", err == nil, err, c.Accept)
			}
			if !c.Accept {
				return
			}
			if req.AuthorizationID != c.AuthorizationID {
				t.Errorf("AuthorizationID = %q, want %q", req.AuthorizationID, c.AuthorizationID)
			}
			if req.SelectedEndpointID != c.SelectedEndpointID {
				t.Errorf("SelectedEndpointID = %q, want %q", req.SelectedEndpointID, c.SelectedEndpointID)
			}
			if string(req.CanonicalBody) != c.CanonicalJSON {
				t.Errorf("CanonicalBody =\n%s\nwant:\n%s", req.CanonicalBody, c.CanonicalJSON)
			}
			if req.DigestHex() != c.SHA256 {
				t.Errorf("DigestHex = %s, want %s", req.DigestHex(), c.SHA256)
			}
			counts := req.CanonicalCounts()
			gotCounts := map[string]string{
				"input_tokens":                counts.InputTokens.String(),
				"output_tokens":               counts.OutputTokens.String(),
				"cache_read_input_tokens":     counts.CacheReadInputTokens.String(),
				"cache_creation_input_tokens": counts.CacheCreationInputTokens.String(),
				"price_tier_input_tokens":     counts.PriceTierInputTokens.String(),
				"reasoning_tokens":            counts.ReasoningTokens.String(),
			}
			for k, want := range c.CanonicalCounts {
				if gotCounts[k] != want {
					t.Errorf("count[%s] = %s, want %s", k, gotCounts[k], want)
				}
			}
		})
		if c.Accept {
			accepted++
		} else {
			rejected++
		}
	}
	if accepted == 0 || rejected == 0 {
		t.Fatalf("expected both accepted (%d) and rejected (%d) hash cases", accepted, rejected)
	}
}

func TestVerdictVectors(t *testing.T) {
	f := loadVectors(t)
	if len(f.VerdictCases) < 50 {
		t.Fatalf("expected at least 50 verdict cases, got %d", len(f.VerdictCases))
	}
	accepts, refuses := 0, 0
	for _, c := range f.VerdictCases {
		t.Run(c.Name, func(t *testing.T) {
			req, err := ParseRequest([]byte(c.RequestBody))
			if err != nil {
				t.Fatalf("ParseRequest: %v", err)
			}
			if req.DigestHex() != c.Expect.CanonicalHash {
				t.Errorf("DigestHex = %s, want %s", req.DigestHex(), c.Expect.CanonicalHash)
			}
			var row *Row
			if c.RowFound {
				if c.Row == nil {
					t.Fatal("row_found true with nil row")
				}
				parsed, status := ParseRow(c.Row.toSettleRow(t))
				if status != RowOK || parsed == nil {
					t.Fatalf("ParseRow status=%v row=%v, want RowOK", status, parsed)
				}
				row = parsed
			}
			byID := make(map[string]catalogEndpointVector, len(c.CatalogEndpoints))
			for _, ep := range c.CatalogEndpoints {
				byID[ep.ID] = ep
			}
			lookup := func(id string) (string, string, bool) {
				ep, ok := byID[id]
				return ep.Provider, ep.ModelID, ok
			}
			env := Env{
				HeartbeatEnabled: c.HeartbeatEnabled,
				TypedRecords:     c.TypedRecords,
				Lookup:           lookup,
			}
			got, pass := EvaluatePreOwner(req, row, c.RowFound, c.Boot.toBootCheck(t), env)
			if pass != PassNone {
				t.Fatalf("unexpected pass cause %q", pass)
			}
			if got.Accepted != c.Expect.Accepted || got.Status != c.Expect.Status || got.Reason != c.Expect.Reason {
				t.Fatalf("verdict = {accepted:%v status:%d reason:%q}, want {accepted:%v status:%d reason:%q}",
					got.Accepted, got.Status, got.Reason, c.Expect.Accepted, c.Expect.Status, c.Expect.Reason)
			}
			if c.Expect.Accepted {
				wantRunning, ok := new(big.Int).SetString(c.Expect.RunningMicro.String(), 10)
				if !ok {
					t.Fatalf("bad running_micro %q", c.Expect.RunningMicro)
				}
				if got.Seq != c.Expect.Seq || got.CapMicro != c.Expect.CapMicro ||
					got.RunningMicro == nil || got.RunningMicro.Cmp(wantRunning) != 0 ||
					got.ClampedRunning != c.Expect.ClampedRunning {
					t.Errorf("accept values = {seq:%d cap:%d running:%v clamped:%d}, want {seq:%d cap:%d running:%s clamped:%d}",
						got.Seq, got.CapMicro, got.RunningMicro, got.ClampedRunning,
						c.Expect.Seq, c.Expect.CapMicro, wantRunning, c.Expect.ClampedRunning)
				}
			}
		})
		if c.Expect.Accepted {
			accepts++
		} else {
			refuses++
		}
	}
	if accepts == 0 || refuses == 0 {
		t.Fatalf("expected both accepts (%d) and refuses (%d)", accepts, refuses)
	}
}

func TestPureEvaluatorVectors(t *testing.T) {
	f := loadVectors(t)
	if len(f.PureCases) < 8 {
		t.Fatalf("expected at least 8 pure cases, got %d", len(f.PureCases))
	}
	for _, c := range f.PureCases {
		t.Run(c.Name, func(t *testing.T) {
			var doc *PricingDocument
			if c.Row.PricingSnapshot != nil {
				var err error
				doc, err = ParsePricingDocument(*c.Row.PricingSnapshot)
				if err != nil {
					t.Fatalf("ParsePricingDocument: %v", err)
				}
			}
			row := &Row{
				Provider:              c.Row.Provider,
				ModelID:               c.Row.ModelID,
				UsageType:             "Credits",
				EstimatedMicrodollars: c.Row.EstimatedMicrodollars,
				Settled:               c.Row.Settled,
				PricingSnapshot:       doc,
				StageDReason:          c.Row.StageDReason,
				StageDPromptTokens:    c.Row.StageDPromptTokens,
				StageDMaxOutputTokens: c.Row.StageDMaxOutputTokens,
				ReceiptFeeBasisPoints: c.Row.ReceiptFeeBasisPoints,
				AppMarkupBasisPoints:  c.Row.AppMarkupBasisPoints,
				EndpointID:            c.Row.EndpointID,
				CandidateEndpointIDs:  c.Row.CandidateEndpointIDs,
				CandidateModelIDs:     c.Row.CandidateModelIDs,
			}
			row.BillingSnapshotEligible = BillingPricingSnapshotEligible(row)
			seq, ok := new(big.Int).SetString(c.Seq.String(), 10)
			if !ok {
				t.Fatalf("bad seq %q", c.Seq)
			}
			usage := IntCounts{
				InputTokens:              c.Usage["input_tokens"],
				OutputTokens:             c.Usage["output_tokens"],
				CacheReadInputTokens:     c.Usage["cache_read_input_tokens"],
				CacheCreationInputTokens: c.Usage["cache_creation_input_tokens"],
				PriceTierInputTokens:     c.Usage["price_tier_input_tokens"],
				ReasoningTokens:          c.Usage["reasoning_tokens"],
			}
			var lookup EndpointLookup
			if len(c.CatalogEndpoints) > 0 {
				byID := make(map[string]catalogEndpointVector, len(c.CatalogEndpoints))
				for _, ep := range c.CatalogEndpoints {
					byID[ep.ID] = ep
				}
				lookup = func(id string) (string, string, bool) {
					ep, ok := byID[id]
					return ep.Provider, ep.ModelID, ok
				}
			}
			got := EvaluatePure(row, seq, c.SelectedEndpointID, usage, c.Stream, lookup)
			if got.Accepted != c.Expect.Accepted || got.Reason != c.Expect.Reason {
				t.Fatalf("EvaluatePure = {accepted:%v reason:%q}, want {accepted:%v reason:%q}",
					got.Accepted, got.Reason, c.Expect.Accepted, c.Expect.Reason)
			}
			if c.Expect.Accepted {
				if got.Status != http.StatusOK {
					t.Errorf("status = %d, want 200", got.Status)
				}
				wantRunning, ok := new(big.Int).SetString(c.Expect.RunningMicro.String(), 10)
				if !ok {
					t.Fatalf("bad running_micro %q", c.Expect.RunningMicro)
				}
				if got.CapMicro != c.Expect.CapMicro ||
					got.RunningMicro == nil || got.RunningMicro.Cmp(wantRunning) != 0 ||
					got.ClampedRunning != c.Expect.ClampedRunning {
					t.Errorf("accept values = {cap:%d running:%v clamped:%d}, want {cap:%d running:%s clamped:%d}",
						got.CapMicro, got.RunningMicro, got.ClampedRunning,
						c.Expect.CapMicro, wantRunning, c.Expect.ClampedRunning)
				}
			}
		})
	}
}

func TestParseRowStatusesAndBootPasses(t *testing.T) {
	f := loadVectors(t)
	var openVec, settledVec *rowVector
	for i := range f.VerdictCases {
		c := &f.VerdictCases[i]
		if c.Name == "accept_under_cap_unclamped" {
			openVec = c.Row
		}
		if c.Name == "refuse_settled_row" {
			settledVec = c.Row
		}
	}
	if openVec == nil || settledVec == nil {
		t.Fatal("missing open or settled row vector")
	}

	openRow := openVec.toSettleRow(t)
	parsedOpen, st := ParseRow(openRow)
	if st != RowOK || parsedOpen == nil || parsedOpen.Settled || !parsedOpen.HasEndOfLife {
		t.Fatalf("open second-marked row: st=%v row=%+v", st, parsedOpen)
	}

	settledRow := settledVec.toSettleRow(t)
	parsedSettled, st := ParseRow(settledRow)
	if st != RowOK || parsedSettled == nil || !parsedSettled.Settled {
		t.Fatalf("settled second-marked row: st=%v row=%+v", st, parsedSettled)
	}

	// Row marked only for settles ("settle") is RowNotMarked when payload matches.
	settleOnly := openRow
	settleOnly.LeaseMark = spanner.NullString{StringVal: "settle", Valid: true}
	settleOnly.Payload = spanner.NullString{
		StringVal: strings.Replace(openRow.Payload.StringVal, `"lease_mark":"settle,hb"`, `"lease_mark":"settle"`, 1),
		Valid:     true,
	}
	if _, st := ParseRow(settleOnly); st != RowNotMarked {
		t.Fatalf("settle-only row status = %v, want RowNotMarked", st)
	}

	// Unmarked row (lease_mark NULL) is RowNotMarked when payload matches.
	unmarked := openRow
	unmarked.LeaseMark = spanner.NullString{}
	unmarked.Payload = spanner.NullString{
		StringVal: strings.Replace(openRow.Payload.StringVal, `,"lease_mark":"settle,hb"`, "", 1),
		Valid:     true,
	}
	if _, st := ParseRow(unmarked); st != RowNotMarked {
		t.Fatalf("unmarked row status = %v, want RowNotMarked", st)
	}

	// Damaged second-marked row is RowUnreadable.
	damaged := openRow
	damaged.Payload = spanner.NullString{StringVal: "{not json", Valid: true}
	if _, st := ParseRow(damaged); st != RowUnreadable {
		t.Fatalf("damaged payload status = %v, want RowUnreadable", st)
	}
	noLeaseID := openRow
	noLeaseID.LeaseID = spanner.NullString{}
	if _, st := ParseRow(noLeaseID); st != RowUnreadable {
		t.Fatalf("missing lease_id status = %v, want RowUnreadable", st)
	}
	mismatchMark := settleOnly
	mismatchMark.Payload = openRow.Payload
	if _, st := ParseRow(mismatchMark); st != RowUnreadable {
		t.Fatalf("mismatched lease_mark status = %v, want RowUnreadable", st)
	}

	// Boot unread with matching kid passes through; wrong kid with unread refuses 401.
	req, err := ParseRequest([]byte(
		`{"authorization_id":"` + parsedOpen.AuthorizationID + `","seq":1,"started_at_ms":1791979200000,` +
			`"selected_endpoint_id":"` + parsedOpen.EndpointID + `","usage":{"input_tokens":10,"output_tokens":5},` +
			`"elapsed_ms":100,"stream":true}`,
	))
	if err != nil {
		t.Fatal(err)
	}
	env := Env{HeartbeatEnabled: true, TypedRecords: true}
	if _, pass := EvaluatePreOwner(req, parsedOpen, true, BootCheck{State: BootUnread, Kid: parsedOpen.StageDBootKid}, env); pass != PassBootUnread {
		t.Fatalf("BootUnread same kid: pass=%q, want %q", pass, PassBootUnread)
	}
	if v, pass := EvaluatePreOwner(req, parsedOpen, true, BootCheck{State: BootUnread, Kid: "other-kid"}, env); pass != PassNone || v.Status != http.StatusUnauthorized || v.Reason != ReasonBootNotAccepted {
		t.Fatalf("BootUnread wrong kid: verdict=%+v pass=%q, want 401 boot_not_accepted", v, pass)
	}
	if _, pass := EvaluatePreOwner(req, parsedOpen, true, BootCheck{State: BootUnchecked}, env); pass != PassBootUnchecked {
		t.Fatalf("BootUnchecked: pass=%q, want %q", pass, PassBootUnchecked)
	}
}
