package edgeheartbeat

import (
	"encoding/hex"
	"encoding/json"
	"go/ast"
	"go/constant"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"math"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

type bodyReadTimeoutVector struct {
	RequestHeaders  map[string]string `json:"request_headers"`
	Status          int               `json:"status"`
	ResponseBody    string            `json:"response_body"`
	ResponseHeaders map[string]string `json:"response_headers"`
}

type vectorFile struct {
	Generator              string                `json:"generator"`
	MaxRequestBodyBytes    int                   `json:"max_request_body_bytes"`
	OmittedResponseHeaders []string              `json:"omitted_response_headers"`
	BodyReadTimeout        bodyReadTimeoutVector `json:"body_read_timeout"`
	HashCases              []hashCase            `json:"hash_cases"`
	VerdictCases           []verdictCase         `json:"verdict_cases"`
	PureCases              []pureCase            `json:"pure_cases"`
	RowCases               []rowCase             `json:"row_cases"`
	PassCases              []passCase            `json:"pass_cases"`
	StreamCases            []streamCase          `json:"stream_cases"`
}

type rowCase struct {
	Name         string    `json:"name"`
	Row          rowVector `json:"row"`
	ExpectStatus string    `json:"expect_status"`
}

type passCase struct {
	Name             string                  `json:"name"`
	CatalogEndpoints []catalogEndpointVector `json:"catalog_endpoints"`
	HeartbeatEnabled bool                    `json:"heartbeat_enabled"`
	TypedRecords     bool                    `json:"typed_records"`
	RowFound         bool                    `json:"row_found"`
	Row              *rowVector              `json:"row"`
	Unleased         bool                    `json:"unleased"`
	RequestBody      string                  `json:"request_body"`
	Boot             bootVector              `json:"boot"`
	ExpectPass       string                  `json:"expect_pass"`
}

type streamStepVector struct {
	Name           string            `json:"name"`
	RequestHeaders map[string]string `json:"request_headers"`
	RequestBody    string            `json:"request_body"`
	Boot           bootVector        `json:"boot"`
	OwnerDeadline  string            `json:"owner_deadline"`
	Expect         verdictExpect     `json:"expect"`
	PreOwner       verdictExpect     `json:"pre_owner"`
}

type streamCase struct {
	Name             string                  `json:"name"`
	CatalogEndpoints []catalogEndpointVector `json:"catalog_endpoints"`
	Row              rowVector               `json:"row"`
	Steps            []streamStepVector      `json:"steps"`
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

type ownerAskRowVector struct {
	Admission string `json:"Admission"`
	Lease     string `json:"Lease"`
	EndOfLife string `json:"EndOfLife"`
}

type ownerAskVector struct {
	Envelope    string            `json:"envelope"`
	Row         ownerAskRowVector `json:"row"`
	GatewaySeq  int64             `json:"gateway_seq"`
	HashHex     string            `json:"hash_hex"`
	Usage       int64             `json:"usage"`
	Running     int64             `json:"running"`
	EchoGranted bool              `json:"echo_granted"`
	Basis       string            `json:"basis"`
	Counts      map[string]int64  `json:"counts"`
	Endpoint    string            `json:"endpoint"`
	Tell        bool              `json:"tell"`
}

type verdictExpect struct {
	Accepted        bool              `json:"accepted"`
	Status          int               `json:"status"`
	Reason          string            `json:"reason"`
	RefusalBy       string            `json:"refusal_by"`
	CanonicalHash   string            `json:"canonical_hash"`
	Seq             int64             `json:"seq"`
	ExpiresAtMS     int64             `json:"expires_at_ms"`
	CapMicro        int64             `json:"cap_micro"`
	RunningMicro    json.Number       `json:"running_micro"`
	ClampedRunning  int64             `json:"clamped_running"`
	ResponseBody    string            `json:"response_body"`
	ResponseHeaders map[string]string `json:"response_headers"`
	OwnerAsk        *ownerAskVector   `json:"owner_ask"`
}

type verdictCase struct {
	Name             string                  `json:"name"`
	CatalogEndpoints []catalogEndpointVector `json:"catalog_endpoints"`
	HeartbeatEnabled bool                    `json:"heartbeat_enabled"`
	TypedRecords     bool                    `json:"typed_records"`
	RowFound         bool                    `json:"row_found"`
	Row              *rowVector              `json:"row"`
	RequestHeaders   map[string]string       `json:"request_headers"`
	RequestBody      string                  `json:"request_body"`
	Boot             bootVector              `json:"boot"`
	OwnerDeadline    string                  `json:"owner_deadline"`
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
	sawAboveHalfMS := false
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
				parsed, status := ParseRowForAnswer(c.Row.toSettleRow(t))
				if status != RowOK || parsed == nil {
					t.Fatalf("ParseRowForAnswer status=%v row=%v, want RowOK", status, parsed)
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
			reqID, ok := EchoRequestID(c.RequestHeaders["X-Request-Id"])
			if !ok {
				t.Fatalf("vector X-Request-Id %q rejected by EchoRequestID", c.RequestHeaders["X-Request-Id"])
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
				ownerDeadline, err := time.Parse(time.RFC3339Nano, c.OwnerDeadline)
				if err != nil {
					t.Fatalf("parse owner_deadline %q: %v", c.OwnerDeadline, err)
				}
				if ownerDeadline.Nanosecond()%1_000_000 > 500_000 {
					sawAboveHalfMS = true
				}
				rep, err := AcceptReply(got.Seq, ownerDeadline.UnixMilli(), got.CapMicro, got.RunningMicro)
				if err != nil {
					t.Fatalf("AcceptReply: %v", err)
				}
				assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, c.Expect)
				hb, err := OwnerHeartbeat(req, row, got)
				if err != nil {
					t.Fatalf("OwnerHeartbeat: %v", err)
				}
				assertOwnerAskMatchesVector(t, hb, c.Expect.OwnerAsk)
			} else {
				rep, err := RefusalReply(got.Status, got.Reason, c.Expect.RefusalBy)
				if err != nil {
					t.Fatalf("RefusalReply: %v", err)
				}
				assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, c.Expect)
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
	if !sawAboveHalfMS {
		t.Fatal("expected at least one accepted verdict vector with a deadline above the half millisecond")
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
	// Open rows remain strict on idempotency fields (both absent with NULL typed
	// fingerprint stays RowUnreadable, unlike settled rows).
	var openPayload map[string]any
	if err := json.Unmarshal([]byte(openRow.Payload.StringVal), &openPayload); err != nil {
		t.Fatal(err)
	}
	delete(openPayload, "idempotency_key")
	delete(openPayload, "idempotency_fingerprint")
	openNoIdemBytes, err := json.Marshal(openPayload)
	if err != nil {
		t.Fatal(err)
	}
	openNoIdem := openRow
	openNoIdem.IdempotencyFingerprint = spanner.NullString{}
	openNoIdem.Payload = spanner.NullString{StringVal: string(openNoIdemBytes), Valid: true}
	if _, st := ParseRow(openNoIdem); st != RowUnreadable {
		t.Fatalf("open row without idempotency fields status = %v, want RowUnreadable", st)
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

func TestRowVectors(t *testing.T) {
	f := loadVectors(t)
	if len(f.RowCases) < 20 {
		t.Fatalf("expected at least 20 row cases, got %d", len(f.RowCases))
	}
	for _, c := range f.RowCases {
		t.Run(c.Name, func(t *testing.T) {
			parsed, st := ParseRow(c.Row.toSettleRow(t))
			var want RowStatus
			switch c.ExpectStatus {
			case "ok":
				want = RowOK
			case "not_marked":
				want = RowNotMarked
			case "unreadable":
				want = RowUnreadable
			default:
				t.Fatalf("unknown expect_status %q", c.ExpectStatus)
			}
			if st != want {
				t.Fatalf("ParseRow status = %v (row=%+v), want %v (%s)", st, parsed, want, c.ExpectStatus)
			}
			if want == RowOK && parsed == nil {
				t.Fatal("RowOK returned nil *Row")
			}
			if want != RowOK && parsed != nil {
				t.Fatalf("non-RowOK (%v) returned non-nil *Row", want)
			}
		})
	}
}

func TestStreamVectors(t *testing.T) {
	f := loadVectors(t)
	if len(f.StreamCases) < 5 {
		t.Fatalf("expected at least 5 stream cases, got %d", len(f.StreamCases))
	}
	sawAboveHalfMS := false
	sawReplayDistinctDeadline := false
	for _, sc := range f.StreamCases {
		t.Run(sc.Name, func(t *testing.T) {
			row, st := ParseRowForAnswer(sc.Row.toSettleRow(t))
			if st != RowOK || row == nil || row.Settled {
				t.Fatalf("ParseRowForAnswer open stream row: st=%v row=%+v", st, row)
			}
			byID := make(map[string]catalogEndpointVector, len(sc.CatalogEndpoints))
			for _, ep := range sc.CatalogEndpoints {
				byID[ep.ID] = ep
			}
			env := Env{
				HeartbeatEnabled: true,
				TypedRecords:     true,
				Lookup: func(id string) (string, string, bool) {
					ep, ok := byID[id]
					return ep.Provider, ep.ModelID, ok
				},
			}
			var (
				heldSeq      int64
				heldHash     string
				heldDeadline time.Time
			)
			for _, step := range sc.Steps {
				t.Run(step.Name, func(t *testing.T) {
					req, err := ParseRequest([]byte(step.RequestBody))
					if err != nil {
						t.Fatalf("ParseRequest: %v", err)
					}
					if req.DigestHex() != step.PreOwner.CanonicalHash {
						t.Errorf("DigestHex = %s, want %s", req.DigestHex(), step.PreOwner.CanonicalHash)
					}
					got, pass := EvaluatePreOwner(req, row, true, step.Boot.toBootCheck(t), env)
					if pass != PassNone {
						t.Fatalf("unexpected pass cause %q", pass)
					}
					if got.Accepted != step.PreOwner.Accepted || got.Status != step.PreOwner.Status || got.Reason != step.PreOwner.Reason {
						t.Fatalf("verdict = {accepted:%v status:%d reason:%q}, want {accepted:%v status:%d reason:%q}",
							got.Accepted, got.Status, got.Reason, step.PreOwner.Accepted, step.PreOwner.Status, step.PreOwner.Reason)
					}
					reqID, ok := EchoRequestID(step.RequestHeaders["X-Request-Id"])
					if !ok {
						t.Fatalf("step X-Request-Id %q rejected by EchoRequestID", step.RequestHeaders["X-Request-Id"])
					}
					if step.PreOwner.Accepted {
						wantRunning, ok := new(big.Int).SetString(step.PreOwner.RunningMicro.String(), 10)
						if !ok {
							t.Fatalf("bad running_micro %q", step.PreOwner.RunningMicro)
						}
						if got.Seq != step.PreOwner.Seq || got.CapMicro != step.PreOwner.CapMicro ||
							got.RunningMicro == nil || got.RunningMicro.Cmp(wantRunning) != 0 ||
							got.ClampedRunning != step.PreOwner.ClampedRunning {
							t.Errorf("accept values = {seq:%d cap:%d running:%v clamped:%d}, want {seq:%d cap:%d running:%s clamped:%d}",
								got.Seq, got.CapMicro, got.RunningMicro, got.ClampedRunning,
								step.PreOwner.Seq, step.PreOwner.CapMicro, wantRunning, step.PreOwner.ClampedRunning)
						}
						hb, err := OwnerHeartbeat(req, row, got)
						if err != nil {
							t.Fatalf("OwnerHeartbeat: %v", err)
						}
						assertOwnerAskMatchesVector(t, hb, step.Expect.OwnerAsk)
						if step.Expect.Accepted {
							candDeadline, err := time.Parse(time.RFC3339Nano, step.OwnerDeadline)
							if err != nil {
								t.Fatalf("parse owner_deadline %q: %v", step.OwnerDeadline, err)
							}
							effectiveDeadline := candDeadline
							if heldSeq == step.Expect.Seq && heldHash == step.Expect.CanonicalHash {
								if candDeadline.UnixMilli() == heldDeadline.UnixMilli() {
									t.Fatalf("replay candidate deadline %s matches original %s",
										step.OwnerDeadline, heldDeadline.Format(time.RFC3339Nano))
								}
								effectiveDeadline = heldDeadline
								sawReplayDistinctDeadline = true
							} else {
								heldSeq = step.Expect.Seq
								heldHash = step.Expect.CanonicalHash
								heldDeadline = candDeadline
								if candDeadline.Nanosecond()%1_000_000 > 500_000 {
									sawAboveHalfMS = true
								}
							}
							rep, err := AcceptReply(got.Seq, effectiveDeadline.UnixMilli(), got.CapMicro, got.RunningMicro)
							if err != nil {
								t.Fatalf("AcceptReply: %v", err)
							}
							assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, step.Expect)
						} else {
							rep, err := RefusalReply(step.Expect.Status, step.Expect.Reason, step.Expect.RefusalBy)
							if err != nil {
								t.Fatalf("RefusalReply: %v", err)
							}
							assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, step.Expect)
						}
					} else {
						rep, err := RefusalReply(got.Status, got.Reason, step.Expect.RefusalBy)
						if err != nil {
							t.Fatalf("RefusalReply: %v", err)
						}
						assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, step.Expect)
					}
				})
			}
		})
	}
	if !sawAboveHalfMS {
		t.Fatal("expected at least one accepted stream step with a deadline above the half millisecond")
	}
	if !sawReplayDistinctDeadline {
		t.Fatal("expected at least one replay stream step with a candidate deadline distinct from its original")
	}
}

func discoverGoReasonsAndPasses(t *testing.T, fset *token.FileSet, files []*ast.File) (reasons map[string]string, passes map[PassCause]string) {
	t.Helper()
	reasons = map[string]string{}
	passes = map[PassCause]string{}

	info := &types.Info{
		Types: map[ast.Expr]types.TypeAndValue{},
		Defs:  map[*ast.Ident]types.Object{},
	}
	conf := types.Config{
		Importer: importer.Default(),
		// Ignore unresolved non-stdlib imports so go/types still evaluates all
		// package-level constant values and Verdict/PassCause expressions.
		Error: func(error) {},
	}
	pkg, _ := conf.Check("edgeheartbeat", fset, files, info)
	if pkg == nil {
		t.Fatal("go/types failed to build edgeheartbeat package")
	}

	// 1. Discover every Reason* and Pass* / PassCause constant by its evaluated
	// constant value (handling computed constants such as "a" + "b").
	scope := pkg.Scope()
	for _, name := range scope.Names() {
		c, ok := scope.Lookup(name).(*types.Const)
		if !ok || c.Val() == nil || c.Val().Kind() != constant.String {
			continue
		}
		val := constant.StringVal(c.Val())
		isPassType := false
		if named, ok := types.Unalias(c.Type()).(*types.Named); ok && named.Obj().Name() == "PassCause" {
			isPassType = true
		}
		if strings.HasPrefix(name, "Reason") {
			if prev, dup := reasons[val]; dup {
				t.Fatalf("duplicate Reason value %q (%s and %s)", val, prev, name)
			}
			reasons[val] = name
		}
		if isPassType || strings.HasPrefix(name, "Pass") {
			if name == "PassNone" && val == "" {
				continue
			}
			pc := PassCause(val)
			if prev, dup := passes[pc]; dup {
				t.Fatalf("duplicate PassCause value %q (%s and %s)", val, prev, name)
			}
			passes[pc] = name
		}
	}

	// 2. Discover every constant-valued expression whose type after conversion is
	// PassCause (including implicit conversions in returns, assignments, calls,
	// and composite literals), and every Reason in a Verdict composite literal
	// (keyed or unkeyed) or assignment.
	constString := func(expr ast.Expr) (string, bool) {
		tv, ok := info.Types[expr]
		if !ok || tv.Value == nil || tv.Value.Kind() != constant.String {
			return "", false
		}
		return constant.StringVal(tv.Value), true
	}
	// An alias of either type (type P = PassCause) names the same type.
	isPassCauseType := func(t types.Type) bool {
		named, ok := types.Unalias(t).(*types.Named)
		return ok && named.Obj().Name() == "PassCause"
	}
	isVerdictType := func(expr ast.Expr) bool {
		t := info.TypeOf(expr)
		if t == nil {
			return false
		}
		if ptr, ok := types.Unalias(t).(*types.Pointer); ok {
			t = ptr.Elem()
		}
		named, ok := types.Unalias(t).(*types.Named)
		return ok && named.Obj().Name() == "Verdict"
	}
	verdictReasonIdx := -1
	if obj := pkg.Scope().Lookup("Verdict"); obj != nil {
		if st, ok := obj.Type().Underlying().(*types.Struct); ok {
			for i := 0; i < st.NumFields(); i++ {
				if st.Field(i).Name() == "Reason" {
					verdictReasonIdx = i
					break
				}
			}
		}
	}

	for _, tv := range info.Types {
		if tv.Value == nil || tv.Value.Kind() != constant.String || !isPassCauseType(tv.Type) {
			continue
		}
		val := constant.StringVal(tv.Value)
		if val == "" {
			continue
		}
		pc := PassCause(val)
		if _, exists := passes[pc]; !exists {
			passes[pc] = "<const-expr>"
		}
	}

	for _, file := range files {
		ast.Inspect(file, func(n ast.Node) bool {
			if cl, ok := n.(*ast.CompositeLit); ok && isVerdictType(cl) && len(cl.Elts) > 0 {
				if _, isKeyed := cl.Elts[0].(*ast.KeyValueExpr); isKeyed {
					for _, elt := range cl.Elts {
						kv, ok := elt.(*ast.KeyValueExpr)
						if !ok {
							continue
						}
						if key, ok := kv.Key.(*ast.Ident); ok && key.Name == "Reason" {
							if val, ok := constString(kv.Value); ok && val != "" {
								if _, exists := reasons[val]; !exists {
									reasons[val] = "<const-expr>"
								}
							}
						}
					}
				} else if verdictReasonIdx >= 0 && verdictReasonIdx < len(cl.Elts) {
					if val, ok := constString(cl.Elts[verdictReasonIdx]); ok && val != "" {
						if _, exists := reasons[val]; !exists {
							reasons[val] = "<const-expr>"
						}
					}
				}
			}
			if as, ok := n.(*ast.AssignStmt); ok {
				for i, lhs := range as.Lhs {
					sel, ok := lhs.(*ast.SelectorExpr)
					if !ok || sel.Sel.Name != "Reason" || i >= len(as.Rhs) || !isVerdictType(sel.X) {
						continue
					}
					if val, ok := constString(as.Rhs[i]); ok && val != "" {
						if _, exists := reasons[val]; !exists {
							reasons[val] = "<const-expr>"
						}
					}
				}
			}
			return true
		})
	}
	if len(reasons) == 0 || len(passes) == 0 {
		t.Fatalf("failed to discover Go reasons (%d) or pass causes (%d)", len(reasons), len(passes))
	}
	return reasons, passes
}

func declaredGoReasonsAndPasses(t *testing.T) (reasons map[string]string, passes map[PassCause]string) {
	t.Helper()
	matches, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatalf("glob *.go: %v", err)
	}
	fset := token.NewFileSet()
	var files []*ast.File
	for _, path := range matches {
		if strings.HasSuffix(path, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatalf("parse %s: %v", path, err)
		}
		files = append(files, file)
	}
	return discoverGoReasonsAndPasses(t, fset, files)
}

func TestVocabularyDiscoveryFindsComputedConstants(t *testing.T) {
	const src = `package edgeheartbeat

type PassCause string

type Verdict struct {
	Accepted bool
	Status   int
	Reason   string
}

const (
	ReasonBase      = "base_reason"
	ReasonComputed  = "new_" + "reason"
	hiddenPrefix    = "inline_"
	PassBase        PassCause = "pass_base"
	PassComputed    PassCause = "pass_" + "computed"
)

func synthetic() (Verdict, Verdict, Verdict, []Verdict, PassCause) {
	var v Verdict
	v.Reason = "assigned_" + "reason"
	elided := []Verdict{{false, 409, "elided_" + "reason"}}
	return Verdict{Reason: ReasonComputed},
		Verdict{Reason: hiddenPrefix + "reason"},
		Verdict{false, 409, "unkeyed_" + "reason"},
		elided,
		PassCause("pass_" + "inline")
}

func implicitReturnPass() (Verdict, PassCause) {
	return Verdict{}, "new_" + "pass"
}

func implicitAssignPass() PassCause {
	var p PassCause
	p = "assigned_" + "pass"
	return p
}

type P = PassCause
type V = Verdict
type VP = *Verdict

const viaAlias P = "const_" + "aliased_pass"

func aliased() (P, V) {
	var p P = "aliased_" + "pass"
	return p, V{Reason: "aliased_" + "reason"}
}

func setThroughPointerAlias(v VP) {
	v.Reason = "pointer_" + "reason"
}
`
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, "synthetic.go", src, 0)
	if err != nil {
		t.Fatalf("parse synthetic source: %v", err)
	}
	reasons, passes := discoverGoReasonsAndPasses(t, fset, []*ast.File{f})
	for _, want := range []string{
		"base_reason",
		"new_reason",
		"inline_reason",
		"assigned_reason",
		"unkeyed_reason",
		"elided_reason",
		"aliased_reason",
		"pointer_reason",
	} {
		if _, ok := reasons[want]; !ok {
			t.Errorf("missed reason %q; discovered=%v", want, reasons)
		}
	}
	for _, want := range []PassCause{
		"pass_base",
		"pass_computed",
		"pass_inline",
		"new_pass",
		"assigned_pass",
		"aliased_pass",
		"const_aliased_pass",
	} {
		if _, ok := passes[want]; !ok {
			t.Errorf("missed pass cause %q; discovered=%v", want, passes)
		}
	}
	// A package constant of an alias type is found by its type, under its own
	// name, not only as an expression.
	if got := passes["const_aliased_pass"]; got != "viaAlias" {
		t.Errorf("const_aliased_pass found as %q, want the constant viaAlias", got)
	}
}

func TestVocabularyCoverageFromGoSource(t *testing.T) {
	f := loadVectors(t)
	declaredReasons, declaredPasses := declaredGoReasonsAndPasses(t)

	seenReasons := map[string]bool{}
	for _, c := range f.VerdictCases {
		req, err := ParseRequest([]byte(c.RequestBody))
		if err != nil {
			t.Fatalf("%s: ParseRequest: %v", c.Name, err)
		}
		var row *Row
		if c.RowFound {
			parsed, status := ParseRow(c.Row.toSettleRow(t))
			if status != RowOK || parsed == nil {
				t.Fatalf("%s: ParseRow status=%v", c.Name, status)
			}
			row = parsed
		}
		byID := make(map[string]catalogEndpointVector, len(c.CatalogEndpoints))
		for _, ep := range c.CatalogEndpoints {
			byID[ep.ID] = ep
		}
		env := Env{
			HeartbeatEnabled: c.HeartbeatEnabled,
			TypedRecords:     c.TypedRecords,
			Lookup: func(id string) (string, string, bool) {
				ep, ok := byID[id]
				return ep.Provider, ep.ModelID, ok
			},
		}
		got, pass := EvaluatePreOwner(req, row, c.RowFound, c.Boot.toBootCheck(t), env)
		if pass != PassNone {
			t.Fatalf("%s: unexpected pass %q", c.Name, pass)
		}
		if !got.Accepted {
			seenReasons[got.Reason] = true
		}
	}

	seenPasses := map[PassCause]bool{}
	for _, c := range f.PassCases {
		t.Run(c.Name, func(t *testing.T) {
			req, err := ParseRequest([]byte(c.RequestBody))
			if err != nil {
				t.Fatalf("ParseRequest: %v", err)
			}
			var row *Row
			if c.RowFound {
				if c.Unleased {
					if c.Row == nil || c.Row.PricingSnapshot == nil || c.Row.StageDBootKid == nil {
						t.Fatal("unleased pass case missing row fields")
					}
					doc, err := ParsePricingDocument(*c.Row.PricingSnapshot)
					if err != nil {
						t.Fatalf("ParsePricingDocument: %v", err)
					}
					row = &Row{
						AuthorizationID:       c.Row.AuthorizationID,
						WorkspaceID:           c.Row.WorkspaceID,
						ModelID:               c.Row.ModelID,
						Provider:              c.Row.Provider,
						UsageType:             c.Row.UsageType,
						EstimatedMicrodollars: c.Row.EstimatedMicrodollars,
						Settled:               c.Row.Settled,
						StageDBootKid:         *c.Row.StageDBootKid,
						PricingSnapshot:       doc,
						FastpathEnvelope:      "",
					}
				} else {
					parsed, status := ParseRow(c.Row.toSettleRow(t))
					if status != RowOK || parsed == nil {
						t.Fatalf("ParseRow status=%v", status)
					}
					row = parsed
				}
			}
			byID := make(map[string]catalogEndpointVector, len(c.CatalogEndpoints))
			for _, ep := range c.CatalogEndpoints {
				byID[ep.ID] = ep
			}
			env := Env{
				HeartbeatEnabled: c.HeartbeatEnabled,
				TypedRecords:     c.TypedRecords,
				Lookup: func(id string) (string, string, bool) {
					ep, ok := byID[id]
					return ep.Provider, ep.ModelID, ok
				},
			}
			_, pass := EvaluatePreOwner(req, row, c.RowFound, c.Boot.toBootCheck(t), env)
			if pass != PassCause(c.ExpectPass) {
				t.Fatalf("EvaluatePreOwner pass = %q, want %q", pass, c.ExpectPass)
			}
			seenPasses[pass] = true
		})
	}

	for reason, constName := range declaredReasons {
		if !seenReasons[reason] {
			t.Errorf("Go refusal reason %s (%q) has no covering vector case", constName, reason)
		}
	}
	for reason := range seenReasons {
		if _, ok := declaredReasons[reason]; !ok {
			t.Errorf("vector produced undeclared Go refusal reason %q", reason)
		}
	}
	for pass, constName := range declaredPasses {
		if !seenPasses[pass] {
			t.Errorf("Go pass cause %s (%q) has no covering vector case", constName, pass)
		}
	}
	for pass := range seenPasses {
		if _, ok := declaredPasses[pass]; !ok {
			t.Errorf("vector produced undeclared Go pass cause %q", pass)
		}
	}
}

func TestSignedReceiptPriceArbitraryPrecisionMaxInt64(t *testing.T) {
	// Python: (100 * (10_000 + (2**63 - 1)) + 10_549) // 10_550
	//       = 87425327363552473
	got, err := SignedReceiptPriceMicrodollars(big.NewInt(100), math.MaxInt64)
	if err != nil {
		t.Fatalf("SignedReceiptPriceMicrodollars: %v", err)
	}
	want, _ := new(big.Int).SetString("87425327363552473", 10)
	if got.Sign() <= 0 || got.Cmp(want) != 0 {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestParseRowOmitsAnswerOnlyFields(t *testing.T) {
	f := loadVectors(t)
	var openVec *verdictCase
	for i := range f.VerdictCases {
		if f.VerdictCases[i].Name == "accept_under_cap_unclamped" {
			openVec = &f.VerdictCases[i]
			break
		}
	}
	if openVec == nil || openVec.Row == nil {
		t.Fatal("missing accept_under_cap_unclamped vector")
	}
	rawRow := openVec.Row.toSettleRow(t)
	compareRow, st := ParseRow(rawRow)
	if st != RowOK || compareRow == nil {
		t.Fatalf("ParseRow status=%v row=%+v", st, compareRow)
	}
	if compareRow.Admission != "" {
		t.Fatalf("ParseRow computed Admission %q on non-answering path", compareRow.Admission)
	}
	for _, cand := range compareRow.PricingSnapshot.Candidates {
		if cand.Raw != nil {
			t.Fatalf("ParseRow retained raw pricing object for %s on non-answering path", cand.EndpointID)
		}
	}
	if _, err := Basis(compareRow, compareRow.EndpointID); err == nil {
		t.Fatal("Basis unexpectedly succeeded without raw pricing object")
	}
	req, err := ParseRequest([]byte(openVec.RequestBody))
	if err != nil {
		t.Fatal(err)
	}
	verdict, pass := EvaluatePreOwner(req, compareRow, true, openVec.Boot.toBootCheck(t), Env{
		HeartbeatEnabled: true, TypedRecords: true,
	})
	if pass != PassNone || !verdict.Accepted {
		t.Fatalf("EvaluatePreOwner = %+v pass=%q", verdict, pass)
	}
	if _, err := OwnerHeartbeat(req, compareRow, verdict); err == nil {
		t.Fatal("OwnerHeartbeat unexpectedly succeeded without Admission")
	}

	answerRow, st := ParseRowForAnswer(rawRow)
	if st != RowOK || answerRow == nil {
		t.Fatalf("ParseRowForAnswer status=%v row=%+v", st, answerRow)
	}
	if answerRow.Admission == "" {
		t.Fatal("ParseRowForAnswer did not compute Admission")
	}
	for _, cand := range answerRow.PricingSnapshot.Candidates {
		if cand.Raw == nil {
			t.Fatalf("ParseRowForAnswer dropped raw pricing object for %s", cand.EndpointID)
		}
	}
	if _, err := OwnerHeartbeat(req, answerRow, verdict); err != nil {
		t.Fatalf("OwnerHeartbeat on ParseRowForAnswer row: %v", err)
	}
	noAdmission := *answerRow
	noAdmission.Admission = ""
	if _, err := OwnerHeartbeat(req, &noAdmission, verdict); err == nil {
		t.Fatal("OwnerHeartbeat unexpectedly succeeded with only Admission cleared")
	}
}

func TestBodyReadTimeoutVector(t *testing.T) {
	f := loadVectors(t)
	v := f.BodyReadTimeout
	reqID, ok := EchoRequestID(v.RequestHeaders["X-Request-Id"])
	if !ok {
		t.Fatalf("vector X-Request-Id %q rejected by EchoRequestID", v.RequestHeaders["X-Request-Id"])
	}
	rep, err := ErrorReply(http.StatusRequestTimeout, "Request body timed out", badRequestType, true)
	if err != nil {
		t.Fatalf("ErrorReply: %v", err)
	}
	assertReplyMatchesVector(t, rep, reqID, f.OmittedResponseHeaders, verdictExpect{
		Status:          v.Status,
		ResponseBody:    v.ResponseBody,
		ResponseHeaders: v.ResponseHeaders,
	})
}

func TestEchoRequestID(t *testing.T) {
	for _, tc := range []struct {
		raw    string
		wantID string
		wantOK bool
	}{
		{"hb-42", "hb-42", true},
		{" \t\r\nhb_42-ok\xa0 ", "hb_42-ok", true},
		{strings.Repeat("a", 64), strings.Repeat("a", 64), true},
		{strings.Repeat("a", 65), "", false},
		{"", "", false},
		{"   ", "", false},
		{"hb 42", "", false},
		{"hb/42", "", false},
		{"hb:42", "", false},
	} {
		got, ok := EchoRequestID(tc.raw)
		if got != tc.wantID || ok != tc.wantOK {
			t.Errorf("EchoRequestID(%q) = (%q, %v), want (%q, %v)", tc.raw, got, ok, tc.wantID, tc.wantOK)
		}
	}
}

func assertReplyMatchesVector(t *testing.T, got Reply, requestID string, omitted []string, want verdictExpect) {
	t.Helper()
	if got.Status != want.Status {
		t.Errorf("reply status = %d, want %d", got.Status, want.Status)
	}
	if string(got.Body) != want.ResponseBody {
		t.Errorf("reply body =\n%s\nwant:\n%s", got.Body, want.ResponseBody)
	}
	hdr := http.Header{}
	got.WriteHeaders(hdr, requestID)
	skip := map[string]bool{}
	for _, name := range omitted {
		skip[strings.ToLower(name)] = true
	}
	gotHeaders := map[string]string{}
	for k, vals := range hdr {
		lower := strings.ToLower(k)
		if skip[lower] {
			continue
		}
		if len(vals) != 1 {
			t.Errorf("reply header %s has %d values, want 1", k, len(vals))
			continue
		}
		gotHeaders[lower] = vals[0]
	}
	if len(gotHeaders) != len(want.ResponseHeaders) {
		t.Errorf("reply headers = %v, want %v", gotHeaders, want.ResponseHeaders)
	}
	for k, v := range want.ResponseHeaders {
		if gotHeaders[k] != v {
			t.Errorf("reply header %s = %q, want %q", k, gotHeaders[k], v)
		}
	}
}

func assertOwnerAskMatchesVector(t *testing.T, got frontdoor.HeartbeatOf, want *ownerAskVector) {
	t.Helper()
	if want == nil {
		t.Fatal("missing owner_ask vector")
	}
	if got.Envelope != want.Envelope {
		t.Errorf("Envelope = %q, want %q", got.Envelope, want.Envelope)
	}
	if got.Row == nil {
		t.Fatal("Row is nil")
	}
	wantEOL, err := time.Parse(time.RFC3339Nano, want.Row.EndOfLife)
	if err != nil {
		t.Fatalf("parse EndOfLife %q: %v", want.Row.EndOfLife, err)
	}
	if got.Row.Admission != want.Row.Admission || got.Row.Lease != want.Row.Lease ||
		!got.Row.EndOfLife.Equal(wantEOL) || got.Row.Unmarked {
		t.Errorf("Row = %+v, want %+v", got.Row, want.Row)
	}
	if got.GatewaySeq != want.GatewaySeq || hex.EncodeToString(got.Hash) != want.HashHex ||
		got.Usage != want.Usage || got.Running != want.Running ||
		got.EchoGranted != want.EchoGranted || got.Endpoint != want.Endpoint ||
		got.Tell != want.Tell || got.Check || !got.Echoed.IsZero() {
		t.Errorf("owner heartbeat fields = %+v, want %+v", got, want)
	}
	if string(got.Basis) != want.Basis {
		t.Errorf("Basis =\n%s\nwant:\n%s", got.Basis, want.Basis)
	}
	if got.Counts == nil {
		t.Fatal("Counts is nil")
	}
	gotCounts := map[string]int64{
		"input_tokens":                got.Counts.InputTokens,
		"output_tokens":               got.Counts.OutputTokens,
		"cache_read_input_tokens":     got.Counts.CacheReadInputTokens,
		"cache_creation_input_tokens": got.Counts.CacheCreationInputTokens,
		"price_tier_input_tokens":     got.Counts.PriceTierInputTokens,
		"reasoning_tokens":            got.Counts.ReasoningTokens,
	}
	for k, v := range want.Counts {
		if gotCounts[k] != v {
			t.Errorf("Counts[%s] = %d, want %d", k, gotCounts[k], v)
		}
	}
}

func TestLeasedNotStreamingNeverAnsweredAsStream(t *testing.T) {
	f := loadVectors(t)
	var baseVerdict *verdictCase
	for i := range f.VerdictCases {
		if f.VerdictCases[i].Name == "accept_under_cap_unclamped" {
			baseVerdict = &f.VerdictCases[i]
			break
		}
	}
	if baseVerdict == nil || baseVerdict.Row == nil {
		t.Fatal("missing accept_under_cap_unclamped verdict case")
	}
	req, err := ParseRequest([]byte(baseVerdict.RequestBody))
	if err != nil {
		t.Fatalf("ParseRequest: %v", err)
	}
	row, st := ParseRowForAnswer(baseVerdict.Row.toSettleRow(t))
	if st != RowOK || row == nil {
		t.Fatalf("ParseRowForAnswer status=%v", st)
	}

	// BillingPricingSnapshotEligible accepts StageDLeasedNotStreaming under ok's rules.
	row.StageDReason = gwauth.StageDLeasedNotStreaming
	if !BillingPricingSnapshotEligible(row) {
		t.Fatal("BillingPricingSnapshotEligible = false for StageDLeasedNotStreaming, want true")
	}
	row.BillingSnapshotEligible = true

	// EvaluatePure and EvaluatePreOwner both refuse StageDLeasedNotStreaming with out_of_cohort.
	gotPure := EvaluatePure(row, big.NewInt(1), req.SelectedEndpointID, IntCounts{InputTokens: 10, OutputTokens: 5}, true, nil)
	if gotPure.Accepted || gotPure.Reason != ReasonOutOfCohort {
		t.Fatalf("EvaluatePure = {accepted:%v reason:%q}, want out_of_cohort", gotPure.Accepted, gotPure.Reason)
	}
	env := Env{HeartbeatEnabled: true, TypedRecords: true}
	gotPre, pass := EvaluatePreOwner(req, row, true, baseVerdict.Boot.toBootCheck(t), env)
	if pass != PassNone || gotPre.Accepted || gotPre.Reason != ReasonOutOfCohort {
		t.Fatalf("EvaluatePreOwner = ({accepted:%v reason:%q}, pass=%q), want out_of_cohort", gotPre.Accepted, gotPre.Reason, pass)
	}
}

func TestLeasedMessagesNeverAnsweredAsStream(t *testing.T) {
	f := loadVectors(t)
	var baseVerdict *verdictCase
	for i := range f.VerdictCases {
		if f.VerdictCases[i].Name == "accept_under_cap_unclamped" {
			baseVerdict = &f.VerdictCases[i]
			break
		}
	}
	if baseVerdict == nil || baseVerdict.Row == nil {
		t.Fatal("missing accept_under_cap_unclamped verdict case")
	}
	req, err := ParseRequest([]byte(baseVerdict.RequestBody))
	if err != nil {
		t.Fatalf("ParseRequest: %v", err)
	}
	row, st := ParseRowForAnswer(baseVerdict.Row.toSettleRow(t))
	if st != RowOK || row == nil {
		t.Fatalf("ParseRowForAnswer status=%v", st)
	}

	// BillingPricingSnapshotEligible accepts StageDLeasedMessages under ok's rules.
	row.StageDReason = gwauth.StageDLeasedMessages
	if !BillingPricingSnapshotEligible(row) {
		t.Fatal("BillingPricingSnapshotEligible = false for StageDLeasedMessages, want true")
	}
	row.BillingSnapshotEligible = true

	// EvaluatePure and EvaluatePreOwner both refuse StageDLeasedMessages with out_of_cohort.
	gotPure := EvaluatePure(row, big.NewInt(1), req.SelectedEndpointID, IntCounts{InputTokens: 10, OutputTokens: 5}, true, nil)
	if gotPure.Accepted || gotPure.Reason != ReasonOutOfCohort {
		t.Fatalf("EvaluatePure = {accepted:%v reason:%q}, want out_of_cohort", gotPure.Accepted, gotPure.Reason)
	}
	env := Env{HeartbeatEnabled: true, TypedRecords: true}
	gotPre, pass := EvaluatePreOwner(req, row, true, baseVerdict.Boot.toBootCheck(t), env)
	if pass != PassNone || gotPre.Accepted || gotPre.Reason != ReasonOutOfCohort {
		t.Fatalf("EvaluatePreOwner = ({accepted:%v reason:%q}, pass=%q), want out_of_cohort", gotPre.Accepted, gotPre.Reason, pass)
	}
}
