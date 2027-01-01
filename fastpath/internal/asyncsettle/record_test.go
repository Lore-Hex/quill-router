package asyncsettle

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

type settleCase struct {
	Name string `json:"name"`
	// Body is what the gateway sent, and Rules and Now what Python held it to.
	Body         string            `json:"body"`
	Rules        vectorRules       `json:"rules"`
	Now          int64             `json:"now"`
	Row          caseRow           `json:"row"`
	Settle       *caseSettle       `json:"settle"`
	ProviderName string            `json:"provider_name"`
	Expect       caseExpect        `json:"expect"`
	Mode         string            `json:"mode,omitempty"`
	LiveEndpoint *caseLiveEndpoint `json:"live_endpoint,omitempty"`
	Policy       *casePolicy       `json:"policy,omitempty"`
}

type caseLiveEndpoint struct {
	State    string                    `json:"state"`
	Endpoint *routingsnapshot.Endpoint `json:"endpoint,omitempty"`
}

type casePolicy struct {
	AdmissionEnabled            bool     `json:"admission_enabled"`
	AdmissionWorkspaces         []string `json:"admission_workspaces,omitempty"`
	AdmissionExcludedWorkspaces []string `json:"admission_excluded_workspaces,omitempty"`
}

type caseRow struct {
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

type caseSettle struct {
	AuthorizationID string                    `json:"authorization_id"`
	GenerationID    string                    `json:"generation_id"`
	WorkspaceID     string                    `json:"workspace_id"`
	KeyHash         string                    `json:"key_hash"`
	ReservationID   string                    `json:"reservation_id"`
	InvocationNonce string                    `json:"invocation_nonce"`
	Endpoint        string                    `json:"endpoint"`
	Model           string                    `json:"model"`
	Provider        string                    `json:"provider"`
	RouteType       string                    `json:"route_type"`
	Streamed        bool                      `json:"streamed"`
	Usage           billingv1.NormalizedUsage `json:"usage"`
	Charge          int64                     `json:"charge"`
	PayloadHash     string                    `json:"payload_hash"`
	Expires         int64                     `json:"expires"`
	Activity        map[string]any            `json:"activity"`
}

type caseExpect struct {
	Ask          *caseAsk     `json:"ask"`
	Refusal      *caseRefusal `json:"refusal"`
	GoPassReason string       `json:"go_pass_reason,omitempty"`
}

type caseAsk struct {
	FrontDoorBody string     `json:"frontdoor_body"`
	Envelope      string     `json:"envelope"`
	Row           caseAskRow `json:"row"`
	Charge        int64      `json:"charge"`
	Full          string     `json:"full"`
	FullSHA256    string     `json:"full_sha256"`
	Money         string     `json:"money"`
	Origin        string     `json:"origin"`
	Won           string     `json:"won"`
}

type caseAskRow struct {
	Admission string `json:"Admission"`
	Lease     string `json:"Lease"`
	EndOfLife string `json:"EndOfLife"`
}

type caseRefusal struct {
	Stage           string `json:"stage"`
	Reason          string `json:"reason"`
	PythonRule      string `json:"python_rule"`
	StatusCode      int    `json:"status_code"`
	Body            string `json:"body,omitempty"`
	Exclusion       string `json:"exclusion,omitempty"`
	EvaluatedCharge *int64 `json:"evaluated_charge,omitempty"`
	EvaluateError   string `json:"evaluate_error,omitempty"`
}

const settleVectorsEnv = "FASTPATH_EDGE_SETTLE_VECTORS"

func decodeSettleCases(t *testing.T, path string) []settleCase {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}
	var cases []settleCase
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&cases); err != nil {
		t.Fatalf("decode fixture: %v", err)
	}
	return cases
}

func loadCheckedInSettleCases(t *testing.T) []settleCase {
	t.Helper()
	cases := decodeSettleCases(t, filepath.Join("..", "..", "testdata", "edge_settles_v1.json"))
	if len(cases) < 100 {
		t.Fatalf("expected at least 100 cases, got %d", len(cases))
	}
	return cases
}

func loadSettleCases(t *testing.T) []settleCase {
	t.Helper()
	if path := os.Getenv(settleVectorsEnv); path != "" {
		cases := decodeSettleCases(t, path)
		if len(cases) == 0 {
			t.Fatalf("expected at least 1 case in %s, got 0", path)
		}
		return cases
	}
	return loadCheckedInSettleCases(t)
}

func toNullString(s *string) spanner.NullString {
	if s == nil {
		return spanner.NullString{}
	}
	return spanner.NullString{StringVal: *s, Valid: true}
}

func toNullInt64(n *int64) spanner.NullInt64 {
	if n == nil {
		return spanner.NullInt64{}
	}
	return spanner.NullInt64{Int64: *n, Valid: true}
}

func toNullTime(t *testing.T, s *string) spanner.NullTime {
	t.Helper()
	if s == nil {
		return spanner.NullTime{}
	}
	at, err := time.Parse(time.RFC3339Nano, *s)
	if err != nil {
		t.Fatalf("parse timestamp %q: %v", *s, err)
	}
	return spanner.NullTime{Time: at.UTC(), Valid: true}
}

func (v caseRow) toSettleRow(t *testing.T) store.SettleRow {
	t.Helper()
	created, err := time.Parse(time.RFC3339Nano, v.CreatedAt)
	if err != nil {
		t.Fatalf("parse created_at %q: %v", v.CreatedAt, err)
	}
	return store.SettleRow{
		AuthorizationID:           v.AuthorizationID,
		WorkspaceID:               v.WorkspaceID,
		KeyHash:                   v.KeyHash,
		ReservationID:             toNullString(v.ReservationID),
		ModelID:                   v.ModelID,
		Provider:                  v.Provider,
		UsageType:                 v.UsageType,
		EstimatedMicrodollars:     v.EstimatedMicrodollars,
		Settled:                   v.Settled,
		CreatedAt:                 created.UTC(),
		Payload:                   toNullString(v.Payload),
		IdempotencyFingerprint:    toNullString(v.IdempotencyFingerprint),
		FinalizationOutcome:       toNullString(v.FinalizationOutcome),
		FinalizedCostMicrodollars: toNullInt64(v.FinalizedCostMicrodollars),
		StartedAt:                 toNullTime(t, v.StartedAt),
		HeartbeatSeq:              toNullInt64(v.HeartbeatSeq),
		HeartbeatAt:               toNullTime(t, v.HeartbeatAt),
		HeartbeatHash:             toNullString(v.HeartbeatHash),
		SelectedEndpointID:        toNullString(v.SelectedEndpointID),
		DeliveredUsage:            toNullString(v.DeliveredUsage),
		PricingSnapshot:           toNullString(v.PricingSnapshot),
		StageDBootKid:             toNullString(v.StageDBootKid),
		InvocationNonce:           toNullString(v.InvocationNonce),
		GatewayRequestID:          toNullString(v.GatewayRequestID),
		ZeroReapAt:                toNullTime(t, v.ZeroReapAt),
		FinalizedGenerationID:     toNullString(v.FinalizedGenerationID),
		LeaseMark:                 toNullString(v.LeaseMark),
		LeaseID:                   toNullString(v.LeaseID),
	}
}

func (v caseSettle) toSettle() Settle {
	return Settle{
		AuthorizationID: v.AuthorizationID,
		GenerationID:    v.GenerationID,
		WorkspaceID:     v.WorkspaceID,
		KeyHash:         v.KeyHash,
		ReservationID:   v.ReservationID,
		InvocationNonce: v.InvocationNonce,
		Endpoint:        v.Endpoint,
		Model:           v.Model,
		Provider:        v.Provider,
		RouteType:       v.RouteType,
		Streamed:        v.Streamed,
		Usage:           v.Usage,
		Charge:          v.Charge,
		PayloadHash:     v.PayloadHash,
		Expires:         v.Expires,
		Activity:        activityOf(v.Activity),
	}
}

// refusalStageKind reports whether a Python refusal stage occurred before the
// authorization row was read (true) or during row checks (false), and verifies
// that the recorded reason belongs to that stage.
func refusalStageKind(t *testing.T, stage string, want Reason) bool {
	t.Helper()
	switch stage {
	case "parse", "intent":
		if want != ReasonBody {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonBody, want)
		}
		return true
	case "verify":
		switch want {
		case ReasonTicketForm, ReasonTicketSig, ReasonTicketClaims, ReasonAudience,
			ReasonRefund, ReasonTicketBinding, ReasonSnapshotHash:
			return true
		default:
			t.Fatalf("stage %q does not match reason %q", stage, want)
		}
	case "exclusion":
		if want != ReasonExcluded {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonExcluded, want)
		}
		return true
	case "decide_off":
		if want != ReasonDecideOff {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonDecideOff, want)
		}
		return true
	case "price":
		if want != ReasonPrice && want != ReasonUsage {
			t.Fatalf("stage %q does not match reason %q", stage, want)
		}
		return true
	case "ticket_expired":
		if want != ReasonExpired {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonExpired, want)
		}
		return true
	case "verify_ticket":
		if want != ReasonEpoch && want != ReasonJournalRegion && want != ReasonAudience {
			t.Fatalf("stage %q does not match reason %q", stage, want)
		}
		return true
	case "unmarked":
		if want != ReasonNotMarked {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonNotMarked, want)
		}
		return false
	case "read_row":
		if want != ReasonNotAsWritten {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonNotAsWritten, want)
		}
		return false
	case "ticketed_row":
		if want != ReasonNotTickets {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonNotTickets, want)
		}
		return false
	case "let_in":
		if want != ReasonNotLetIn {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonNotLetIn, want)
		}
		return false
	case "settled":
		if want != ReasonSettled {
			t.Fatalf("stage %q expects reason %q, got %q", stage, ReasonSettled, want)
		}
		return false
	case "record":
		if want != ReasonUnrecordable && want != ReasonRecordTooLarge {
			t.Fatalf("stage %q does not match reason %q", stage, want)
		}
		return false
	default:
		t.Fatalf("unknown refusal stage %q", stage)
	}
	return false
}

// syncAskFieldDifferences lists the only ask fields that Python writes
// differently for a synchronous marked settle than Compose writes for an
// asynchronous one. Every other field of Ask.Settle is compared directly.
var syncAskFieldDifferences = map[string]struct {
	syncValue string
	reason    string
}{
	"origin": {
		syncValue: "sync",
		reason:    "Python sends origin \"sync\" to the front door in sync mode, whereas Compose writes \"async_v1\".",
	},
	"won": {
		syncValue: "fastpath_marked.finished",
		reason:    "Python answers a sync settle with fastpath_marked.finished(auth, intent), whereas Compose writes the async acceptance body.",
	},
}

// syncAcceptedReadRefusals lists every corpus sync case that Python accepts
// while Go's async-only Read refuses it because sync mode bypasses the check.
var syncAcceptedReadRefusals = map[string]struct {
	reason Reason
	why    string
}{
	"word:ticket:expired_sync": {
		reason: ReasonExpired,
		why:    "Sync mode reconciles expired tickets, whereas Read requires now < claims.exp.",
	},
	"word:route:decide:sync:decide_route_off": {
		reason: ReasonDecideOff,
		why:    "Sync mode accepts decide settles when async_settle_decide_route is false, whereas Read enforces Rules.Decide.",
	},
	"word:authority:stale_epoch_sync": {
		reason: ReasonEpoch,
		why:    "Sync mode skips fresh-ticket verify_ticket epoch checks, whereas Read requires claims.Epoch == Rules.Epoch.",
	},
	"word:authority:other_journal_region_sync": {
		reason: ReasonJournalRegion,
		why:    "Sync mode skips fresh-ticket verify_ticket journal region checks, whereas Read requires claims.JournalRegion == Rules.JournalRegion.",
	},
}

// pythonExclusionToGo maps every exclusion word Python's billing.exclusion
// returns to the error code Go's billingv1.RequireEligible returns.
var pythonExclusionToGo = map[string]string{
	"untyped":              "untyped",
	"non_credits":          "non_credits",
	"settlement_authority": "settlement_authority",
	"unsupported_route":    "unsupported_route",
	"service_tier":         "service_tier",
	"app_markup":           "app_markup",
	"custom_markup":        "custom_markup",
	"receipt_fee":          "receipt_fee",
	"request_fee":          "request_fee",
	"custom_model":         "custom_model",
	"user_model":           "user_model",
	"tool_cost":            "tool_cost",
	"search_cost":          "search_cost",
	"image_cost":           "image_cost",
	"video_cost":           "video_cost",
	"partner":              "partner",
	"liberty":              "liberty",
	"native_batch":         "native_batch",
	"fusion":               "fusion",
	"polyphemus":           "polyphemus",
	"private_tier_basis":   "private_tier_basis",
}

// pythonEvaluateErrorToGo maps every error word Python's billing.evaluate
// raises to the error code Go's billingv1.Evaluate returns.
var pythonEvaluateErrorToGo = map[string]string{
	"unsupported_endpoint": "unsupported_endpoint",
	"malformed_usage":      "malformed_usage",
	"arithmetic_overflow":  "arithmetic_overflow",
}

// noIntentRefusalStages lists every Python refusal stage that stops before
// intent() returns a SettleOutboxRow. Vectors at these stages carry no settle
// field, and Go's Read is not compared on Settle.
var noIntentRefusalStages = map[string]bool{
	"parse":      true,
	"verify":     true,
	"exclusion":  true,
	"decide_off": true,
	"price":      true,
	"intent":     true,
}

func TestComposeVectors(t *testing.T) {
	cases := loadSettleCases(t)
	var goodCount, refusedCount, taken, ran int
	seenSyncReadRefusals := map[string]bool{}
	for _, c := range cases {
		if c.Expect.Refusal != nil &&
			(c.Expect.Refusal.Stage == "policy_disabled" || c.Expect.Refusal.Stage == "policy_not_taken") {
			continue
		}
		taken++
		if c.Expect.Ask != nil {
			goodCount++
		} else {
			refusedCount++
		}
		t.Run(c.Name, func(t *testing.T) {
			ran++
			row := c.Row.toSettleRow(t)
			read, readReason := Read([]byte(c.Body), c.Rules.toRules(), c.Now)

			if c.Expect.Ask != nil {
				if c.Settle == nil {
					t.Fatalf("accepted vector missing settle")
				}
				s := c.Settle.toSettle()
				composeInput := read
				if c.Mode == "sync" {
					if wantSyncRead, listed := syncAcceptedReadRefusals[c.Name]; listed {
						seenSyncReadRefusals[c.Name] = true
						if read != nil || readReason != wantSyncRead.reason {
							t.Fatalf("sync case %q (%s): Read got settle!=nil=%v reason=%q, want nil / %q",
								c.Name, wantSyncRead.why, read != nil, readReason, wantSyncRead.reason)
						}
						composeInput = &s
					} else {
						if readReason != ReasonNone || read == nil {
							t.Fatalf("unlisted sync case %q refused by Read: reason=%q", c.Name, readReason)
						}
						if !reflect.DeepEqual(*read, s) {
							t.Fatalf("Read settle mismatch:\ngot:  %+v\nwant: %+v", *read, s)
						}
					}
				} else {
					if _, listed := syncAcceptedReadRefusals[c.Name]; listed {
						t.Fatalf("non-sync case %q must not appear in syncAcceptedReadRefusals", c.Name)
					}
					if readReason != ReasonNone || read == nil {
						t.Fatalf("Read refused good case: reason=%q", readReason)
					}
					if !reflect.DeepEqual(*read, s) {
						t.Fatalf("Read settle mismatch:\ngot:  %+v\nwant: %+v", *read, s)
					}
				}

				if c.Expect.GoPassReason != "" {
					provider := c.ProviderName
					if c.LiveEndpoint != nil && c.LiveEndpoint.State == "retired" {
						provider = ""
					}
					passAsk, passReason := Compose(composeInput, row, provider)
					want := Reason(c.Expect.GoPassReason)
					if passAsk != nil || passReason != want {
						t.Fatalf("Compose with provider=%q: got ask!=nil=%v reason=%q, want nil / %q",
							provider, passAsk != nil, passReason, want)
					}
				}

				ask, reason := Compose(composeInput, row, c.ProviderName)
				exp := c.Expect.Ask
				if reason != "" || ask == nil {
					t.Fatalf("expected Ask, got reason=%q ask=%v", reason, ask)
				}
				if ask.Settle.Envelope != exp.Envelope {
					t.Errorf("envelope mismatch: got %q want %q", ask.Settle.Envelope, exp.Envelope)
				}
				if ask.Settle.Row == nil {
					t.Fatalf("expected non-nil Settle.Row")
				}
				if ask.Settle.Row.Admission != exp.Row.Admission {
					t.Errorf("admission mismatch: got %q want %q", ask.Settle.Row.Admission, exp.Row.Admission)
				}
				if ask.Settle.Row.Lease != exp.Row.Lease {
					t.Errorf("lease mismatch: got %q want %q", ask.Settle.Row.Lease, exp.Row.Lease)
				}
				if ask.Settle.Row.Unmarked {
					t.Errorf("expected Unmarked false")
				}
				if gotEOL := gwauth.EndOfLifeText(ask.Settle.Row.EndOfLife); gotEOL != exp.Row.EndOfLife {
					t.Errorf("end_of_life text mismatch: got %q want %q", gotEOL, exp.Row.EndOfLife)
				}
				if ask.Settle.Charge != exp.Charge {
					t.Errorf("charge mismatch: got %d want %d", ask.Settle.Charge, exp.Charge)
				}
				wantOrigin := ask.Settle.Origin
				if c.Mode == "sync" {
					if ask.Settle.Origin != settleOriginAsyncV1 {
						t.Errorf("compose origin mismatch: got %q want %q", ask.Settle.Origin, settleOriginAsyncV1)
					}
					wantOrigin = syncAskFieldDifferences["origin"].syncValue
				}
				if exp.Origin != wantOrigin {
					t.Errorf("origin mismatch: got %q want %q", exp.Origin, wantOrigin)
				}
				if string(ask.Settle.Money) != exp.Money {
					t.Errorf("money mismatch: got %s want %s", ask.Settle.Money, exp.Money)
				}
				if string(ask.Settle.Full) != exp.Full {
					t.Errorf("full record mismatch:\ngot:  %s\nwant: %s", ask.Settle.Full, exp.Full)
				}
				sum := sha256.Sum256(ask.Settle.Full)
				if gotHex := hex.EncodeToString(sum[:]); gotHex != exp.FullSHA256 {
					t.Errorf("full sha256 mismatch: got %s want %s", gotHex, exp.FullSHA256)
				}
				if c.Mode == "sync" {
					if syncAskFieldDifferences["won"].syncValue != "fastpath_marked.finished" {
						t.Fatalf("unexpected sync won rule: %+v", syncAskFieldDifferences["won"])
					}
					open, openReason := parseOpenMarkedRow(row)
					if openReason != ReasonNone {
						t.Fatalf("parseOpenMarkedRow failed: %q", openReason)
					}
					var region any
					if open.hasRegion {
						region = open.region
					}
					wantSyncWon, err := pyjson.Dumps(pyjson.Object{
						{Key: "data", Value: pyjson.Object{
							{Key: "authorization_id", Value: row.AuthorizationID},
							{Key: "settled", Value: true},
							{Key: "disposition", Value: "finalized"},
							{Key: "finalization_outcome", Value: "settled"},
							{Key: "generation_id", Value: composeInput.GenerationID},
							{Key: "cost", Value: float64(composeInput.Charge) / 1_000_000},
							{Key: "cost_microdollars", Value: composeInput.Charge},
							{Key: "usage_type", Value: usageCredits},
							{Key: "limit_usage_type", Value: row.UsageType},
							{Key: "model", Value: composeInput.Model},
							{Key: "endpoint_id", Value: composeInput.Endpoint},
							{Key: "provider", Value: composeInput.Provider},
							{Key: "region", Value: region},
							{Key: "input_tokens", Value: composeInput.Usage.TotalPromptTokens},
							{Key: "output_tokens", Value: composeInput.Usage.OutputTokens},
							{Key: "reasoning_tokens", Value: composeInput.Usage.ReasoningTokens},
							{Key: "cache_read_input_tokens", Value: composeInput.Usage.CacheReadTokens},
						}},
					}, pyjson.Options{SortKeys: false, EnsureASCII: false})
					if err != nil {
						t.Fatalf("encode sync won body: %v", err)
					}
					if string(wantSyncWon) != exp.Won {
						t.Errorf("sync won body mismatch:\ngot:  %s\nwant: %s", wantSyncWon, exp.Won)
					}
				} else if string(ask.Won) != exp.Won {
					t.Errorf("won body mismatch:\ngot:  %s\nwant: %s", ask.Won, exp.Won)
				}

				// Compare the whole decoded SettleOf structure so a field added to
				// frontdoor.SettleOf later cannot be omitted, adjusting only fields
				// listed in syncAskFieldDifferences for sync settles.
				var wire frontdoor.SettleOf
				dec := json.NewDecoder(strings.NewReader(exp.FrontDoorBody))
				dec.DisallowUnknownFields()
				if err := dec.Decode(&wire); err != nil {
					t.Fatalf("decode frontdoor_body: %v", err)
				}
				wantSettle := ask.Settle
				if c.Mode == "sync" {
					wantSettle.Origin = syncAskFieldDifferences["origin"].syncValue
				}
				if !reflect.DeepEqual(wire, wantSettle) {
					t.Errorf("frontdoor_body decoded differently from Ask.Settle: got envelope=%q charge=%d origin=%q endpoint=%q row=%+v fullSame=%v moneySame=%v; want envelope=%q charge=%d origin=%q endpoint=%q row=%+v",
						wire.Envelope, wire.Charge, wire.Origin, wire.Endpoint, wire.Row,
						bytes.Equal(wire.Full, wantSettle.Full), bytes.Equal(wire.Money, wantSettle.Money),
						wantSettle.Envelope, wantSettle.Charge, wantSettle.Origin, wantSettle.Endpoint, wantSettle.Row)
				}
				return
			}

			if c.Expect.Refusal == nil {
				t.Fatalf("vector has neither ask nor refusal")
			}
			ref := c.Expect.Refusal
			want := Reason(ref.Reason)
			if noIntentRefusalStages[ref.Stage] {
				if c.Settle != nil {
					t.Fatalf("stage %q refused before intent() and must carry no settle, got %+v", ref.Stage, c.Settle)
				}
			} else if c.Settle == nil {
				t.Fatalf("stage %q ran past intent() and must carry settle", ref.Stage)
			}
			if refusalStageKind(t, ref.Stage, want) {
				if read != nil {
					t.Fatalf("expected nil Settle on Read refusal (%s), got %+v", ref.Stage, read)
				}
				if readReason != want {
					t.Fatalf("Read reason mismatch for stage %q (%s): got %q want %q",
						ref.Stage, ref.PythonRule, readReason, want)
				}
				switch ref.Stage {
				case "exclusion":
					if ref.Exclusion == "" || ref.EvaluatedCharge != nil || ref.EvaluateError != "" {
						t.Fatalf("exclusion refusal requires only exclusion detail: %+v", ref)
					}
					wantExclusion, ok := pythonExclusionToGo[ref.Exclusion]
					if !ok {
						t.Fatalf("unmapped Python exclusion %q", ref.Exclusion)
					}
					outer, ok := parseOuter([]byte(c.Body))
					if !ok {
						t.Fatalf("exclusion refusal body did not parse")
					}
					observed, err := billingv1.ParseEligibility(outer.observed)
					if err != nil {
						t.Fatalf("ParseEligibility: %v", err)
					}
					err = billingv1.RequireEligible(observed)
					var typed *billingv1.Error
					if !errors.As(err, &typed) {
						t.Fatalf("RequireEligible returned %v, want *billingv1.Error", err)
					}
					if typed.Code != wantExclusion {
						t.Fatalf("exclusion mismatch: Go=%q Python=%q (mapped %q)",
							typed.Code, ref.Exclusion, wantExclusion)
					}
				case "price":
					if ref.Exclusion != "" || (ref.EvaluatedCharge == nil) == (ref.EvaluateError == "") {
						t.Fatalf("price refusal requires exactly one of evaluated_charge or evaluate_error: %+v", ref)
					}
					outer, ok := parseOuter([]byte(c.Body))
					if !ok {
						t.Fatalf("price refusal body did not parse")
					}
					snapshot, err := billingv1.ParseSnapshot(outer.snapshot)
					if err != nil {
						t.Fatalf("ParseSnapshot: %v", err)
					}
					terminal, err := billingv1.ParseEnvelope(outer.terminal)
					if err != nil {
						t.Fatalf("ParseEnvelope: %v", err)
					}
					rawUsage, err := billingv1.ParseRawUsage(outer.rawUsage)
					if err != nil {
						t.Fatalf("ParseRawUsage: %v", err)
					}
					observed, err := billingv1.ParseEligibility(outer.observed)
					if err != nil {
						t.Fatalf("ParseEligibility: %v", err)
					}
					result, err := billingv1.Evaluate(snapshot, terminal.SelectedEndpoint, rawUsage, observed)
					if ref.EvaluatedCharge != nil {
						if err != nil {
							t.Fatalf("Go Evaluate failed with %v, want charge %d", err, *ref.EvaluatedCharge)
						}
						if result.ChargeMicro != *ref.EvaluatedCharge {
							t.Fatalf("evaluated charge mismatch: Go=%d Python=%d",
								result.ChargeMicro, *ref.EvaluatedCharge)
						}
						if want == ReasonPrice && result.ChargeMicro == terminal.ChargeMicro {
							t.Fatalf("price refusal had matching charge %d", result.ChargeMicro)
						}
						if want == ReasonUsage && (result.ChargeMicro != terminal.ChargeMicro || result.Usage == terminal.Usage) {
							t.Fatalf("usage refusal did not disagree on usage after matching charge: got=%+v term=%+v",
								result, terminal)
						}
					} else {
						wantErr, ok := pythonEvaluateErrorToGo[ref.EvaluateError]
						if !ok {
							t.Fatalf("unmapped Python evaluate error %q", ref.EvaluateError)
						}
						var typed *billingv1.Error
						if !errors.As(err, &typed) {
							t.Fatalf("Go Evaluate returned (%+v, %v), want *billingv1.Error %q", result, err, wantErr)
						}
						if typed.Code != wantErr {
							t.Fatalf("evaluate error mismatch: Go=%q Python=%q (mapped %q)",
								typed.Code, ref.EvaluateError, wantErr)
						}
					}
				default:
					if ref.Exclusion != "" || ref.EvaluatedCharge != nil || ref.EvaluateError != "" {
						t.Fatalf("stage %q must not carry exclusion or price refusal detail: %+v", ref.Stage, ref)
					}
				}
				return
			}

			if ref.Exclusion != "" || ref.EvaluatedCharge != nil || ref.EvaluateError != "" {
				t.Fatalf("row-stage refusal %q must not carry exclusion or price refusal detail: %+v", ref.Stage, ref)
			}

			// Row-stage refusal: Read must succeed before Compose checks the row.
			if readReason != ReasonNone || read == nil {
				t.Fatalf("row-stage refusal (%s) was refused early by Read: reason=%q",
					ref.Stage, readReason)
			}
			s := c.Settle.toSettle()
			if !reflect.DeepEqual(*read, s) {
				t.Fatalf("Read settle mismatch:\ngot:  %+v\nwant: %+v", *read, s)
			}
			ask, reason := Compose(read, row, c.ProviderName)
			if ask != nil {
				t.Errorf("expected nil Ask on refusal (%s), got non-nil Ask", ref.PythonRule)
			}
			if reason != want {
				t.Errorf("Compose reason mismatch for stage %q (%s): got %q want %q",
					ref.Stage, ref.PythonRule, reason, want)
			}
		})
	}
	if os.Getenv(settleVectorsEnv) != "" {
		if ran != taken {
			t.Fatalf("ran %d of %d taken cases", ran, taken)
		}
		if len(cases) >= 100 && len(seenSyncReadRefusals) != len(syncAcceptedReadRefusals) {
			for name := range syncAcceptedReadRefusals {
				if !seenSyncReadRefusals[name] {
					t.Errorf("syncAcceptedReadRefusals entry %q was not exercised", name)
				}
			}
		}
	} else if goodCount < 20 || refusedCount < 90 {
		t.Fatalf("unexpected counts: good=%d refused=%d", goodCount, refusedCount)
	}
}

// Minimal fakes implementing auditor.PendingStore, auditor.RecordLog and
// auditor.SettleRowStore so every good Compose record is validated by the real
// auditor settle writer through auditor.NewPending and Pending.Do.
type fakePendingStore struct {
	staged []store.StagedRecord
}

func (f *fakePendingStore) PendingPacks(context.Context, store.PendingPack, int) ([]store.PendingPack, error) {
	return nil, nil
}
func (f *fakePendingStore) LoadWinners(context.Context, store.LeaseRef) ([]store.Pack, time.Time, error) {
	return nil, time.Time{}, nil
}
func (f *fakePendingStore) ReadStagedBatch(context.Context, ...store.StagedKey) ([]store.StagedRecord, error) {
	return f.staged, nil
}
func (f *fakePendingStore) ReadStagedUpTo(_ context.Context, _ int, _ ...store.StagedKey) ([]store.StagedRecord, bool, error) {
	return f.staged, false, nil
}
func (f *fakePendingStore) WriteRecords(context.Context, []store.LeaseRecord) error { return nil }
func (f *fakePendingStore) MarkPackDone(context.Context, store.LeaseRef, int64) (bool, error) {
	return true, nil
}
func (f *fakePendingStore) DropStaged(context.Context, ...store.StagedKey) error { return nil }
func (f *fakePendingStore) RetiredStaged(context.Context, int) ([]store.StagedKey, error) {
	return nil, nil
}

type fakeWaiter struct{}

func (fakeWaiter) Wait(context.Context) (string, error) { return "msg-1", nil }

type fakeRecordLog struct{}

func (fakeRecordLog) Publish(string, string, []byte) auditor.Waiter { return fakeWaiter{} }

type fakeSettleRowStore struct {
	auths map[string]store.CompareAuthRow
	res   map[string]store.CompareReservationRow
	wrote []store.WonSettle
}

func (f *fakeSettleRowStore) ReadSettleAuthorizations(context.Context, []string) (map[string]store.CompareAuthRow, error) {
	return f.auths, nil
}
func (f *fakeSettleRowStore) ReadSettleReservations(context.Context, []string) (map[string]store.CompareReservationRow, error) {
	return f.res, nil
}
func (f *fakeSettleRowStore) ReadSettleGenerations(context.Context, []string) (map[string]store.CompareGenerationRow, error) {
	return map[string]store.CompareGenerationRow{}, nil
}
func (f *fakeSettleRowStore) ReadKeyUsageShards(_ context.Context, keyHashes []string) (map[string]int64, error) {
	out := make(map[string]int64, len(keyHashes))
	for _, h := range keyHashes {
		out[h] = 1
	}
	return out, nil
}
func (f *fakeSettleRowStore) ReadQuarantined(context.Context, []string) (map[string]string, error) {
	return map[string]string{}, nil
}
func (f *fakeSettleRowStore) WriteSettles(_ context.Context, won []store.WonSettle) (store.SettleWrites, error) {
	f.wrote = append(f.wrote, won...)
	results := make([]store.SettleResult, len(won))
	for i, w := range won {
		if w.Unwritable != "" {
			results[i] = store.SettleResult{Done: store.SettleQuarantined, Reason: w.Unwritable}
		} else {
			results[i] = store.SettleResult{Done: store.SettleWritten}
		}
	}
	return store.SettleWrites{
		Winners:  results,
		CommitTS: time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC),
	}, nil
}

func runAuditorOnRecord(t *testing.T, row store.SettleRow, ask *Ask, full []byte, origin string) (store.WonSettle, []string) {
	t.Helper()
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		t.Fatalf("decode row payload: %v", err)
	}
	var idemKey string
	for _, m := range tree.(pyjson.Object) {
		if m.Key == "idempotency_key" {
			idemKey, _ = m.Value.(string)
		}
	}

	ref := store.LeaseRef{Workspace: row.WorkspaceID, LeaseID: row.LeaseID.StringVal}
	leaseAuth := "lease-auth-1"
	digest := sha256.Sum256(full)
	pubAt := time.Date(2026, 10, 14, 12, 0, 1, 0, time.UTC)
	workBytes, err := json.Marshal(map[string]any{
		"v":      1,
		"digest": base64.StdEncoding.EncodeToString(digest[:]),
		"est":    row.EstimatedMicrodollars,
		"origin": origin,
		"began":  pubAt.Format(time.RFC3339Nano),
		"acked":  pubAt.Add(time.Millisecond).Format(time.RFC3339Nano),
	})
	if err != nil {
		t.Fatalf("marshal settle work: %v", err)
	}

	authRow := store.CompareAuthRow{
		AuthorizationID:           row.AuthorizationID,
		WorkspaceID:               row.WorkspaceID,
		KeyHash:                   row.KeyHash,
		ReservationID:             row.ReservationID,
		LeaseID:                   row.LeaseID,
		ModelID:                   row.ModelID,
		Provider:                  row.Provider,
		UsageType:                 row.UsageType,
		EstimatedMicrodollars:     row.EstimatedMicrodollars,
		CreatedAt:                 row.CreatedAt,
		Settled:                   row.Settled,
		IdempotencyFingerprint:    row.IdempotencyFingerprint,
		PricingSnapshot:           row.PricingSnapshot,
		FinalizationOutcome:       row.FinalizationOutcome,
		FinalizedCostMicrodollars: row.FinalizedCostMicrodollars,
		GatewayRequestID:          row.GatewayRequestID,
		StageDBootKid:             row.StageDBootKid,
		InvocationNonce:           row.InvocationNonce,
		ZeroReapAt:                row.ZeroReapAt,
		FinalizedGenerationID:     row.FinalizedGenerationID,
		LeaseMark:                 row.LeaseMark,
		Payload:                   row.Payload,
	}
	scope := gwauth.ScopeOf(row.WorkspaceID, row.KeyHash, idemKey)
	resRow := store.CompareReservationRow{
		ReservationID:          row.ReservationID.StringVal,
		AuthorizationID:        spanner.NullString{StringVal: row.AuthorizationID, Valid: true},
		WorkspaceID:            spanner.NullString{StringVal: row.WorkspaceID, Valid: true},
		KeyHash:                spanner.NullString{StringVal: row.KeyHash, Valid: true},
		IdempotencyScope:       spanner.NullString{StringVal: scope, Valid: true},
		IdempotencyFingerprint: row.IdempotencyFingerprint,
		CreditReservedMicro:    spanner.NullInt64{Int64: 0, Valid: true},
		KeyReservedMicro:       spanner.NullInt64{Int64: 0, Valid: true},
		HoldUsageType:          spanner.NullString{StringVal: "Credits", Valid: true},
		Settled:                false,
	}

	pendingStore := &fakePendingStore{
		staged: []store.StagedRecord{{
			AuthorizationID: leaseAuth,
			Digest:          digest[:],
			Ref:             ref,
			Body:            full,
			MessageID:       "msg-staged-1",
			PublishTime:     pubAt,
			Origin:          origin,
			Origins:         []string{origin},
		}},
	}
	rowStore := &fakeSettleRowStore{
		auths: map[string]store.CompareAuthRow{row.AuthorizationID: authRow},
		res:   map[string]store.CompareReservationRow{row.ReservationID.StringVal: resRow},
	}
	var alerts []string
	pending, err := auditor.NewPending(auditor.PendingConfig{
		Store:   pendingStore,
		Records: fakeRecordLog{},
		Every:   time.Minute,
		Limit:   10,
		Wait:    time.Minute,
		Alert: func(subject, what string) {
			alerts = append(alerts, subject+":"+what)
		},
		Clock: func() time.Time { return pubAt },
		Settles: &auditor.SettleRowsConfig{
			Store: rowStore,
			Open: func(sealed string) (auditor.SealedHold, bool) {
				if sealed != ask.Settle.Envelope {
					return auditor.SealedHold{}, false
				}
				var rowPayload struct {
					StageDReason string `json:"stage_d_reason"`
				}
				_ = json.Unmarshal([]byte(row.Payload.StringVal), &rowPayload)
				return auditor.SealedHold{
					Auth:      leaseAuth,
					Lease:     ref,
					Estimate:  row.EstimatedMicrodollars,
					Stream:    rowPayload.StageDReason == gwauth.StageDOK,
					EndOfLife: ask.Settle.Row.EndOfLife,
					Admission: ask.Settle.Row.Admission,
				}, true
			},
		},
	})
	if err != nil {
		t.Fatalf("auditor.NewPending: %v", err)
	}

	pack := store.Pack{
		CommitVersion: 1,
		Winners: []store.Winner{{
			AuthorizationID: leaseAuth,
			Kind:            "settle",
			Charge:          ask.Settle.Charge,
			RecordID:        "rec-1",
			Work:            workBytes,
		}},
	}
	done, err := pending.Do(context.Background(), ref, pack)
	if err != nil || !done {
		t.Fatalf("pending.Do returned done=%v err=%v", done, err)
	}
	if len(rowStore.wrote) != 1 {
		t.Fatalf("expected 1 WriteSettles entry, got %d", len(rowStore.wrote))
	}
	return rowStore.wrote[0], alerts
}

func TestComposeGoodVectorsAcceptedByAuditor(t *testing.T) {
	cases := loadSettleCases(t)
	checked := 0
	ran := 0
	for _, c := range cases {
		if c.Expect.Ask == nil {
			continue
		}
		checked++
		t.Run(c.Name, func(t *testing.T) {
			ran++
			if c.Settle == nil {
				t.Fatalf("accepted vector missing settle")
			}
			row := c.Row.toSettleRow(t)
			s := c.Settle.toSettle()
			ask, reason := Compose(&s, row, c.ProviderName)
			if reason != "" || ask == nil {
				t.Fatalf("Compose failed: reason=%q", reason)
			}
			if string(ask.Settle.Full) != c.Expect.Ask.Full {
				t.Fatalf("full record mismatch:\ngot:  %s\nwant: %s", ask.Settle.Full, c.Expect.Ask.Full)
			}
			origin := c.Expect.Ask.Origin
			if origin == "" {
				origin = ask.Settle.Origin
			}
			got, alerts := runAuditorOnRecord(t, row, ask, ask.Settle.Full, origin)
			if got.Unwritable != "" || got.Rows == nil {
				t.Fatalf("auditor refused record: unwritable=%q alerts=%q", got.Unwritable, alerts)
			}
			if len(alerts) != 0 {
				t.Fatalf("unexpected auditor alerts: %q", alerts)
			}
			if got.Row != row.AuthorizationID {
				t.Errorf("auditor row mismatch: got %q want %q", got.Row, row.AuthorizationID)
			}
			if got.Rows.Generation == nil || got.Rows.Generation.ID != s.GenerationID {
				t.Errorf("auditor generation mismatch: %+v", got.Rows.Generation)
			}
			if got.Rows.Model != s.Model || got.Rows.Provider != s.Provider {
				t.Errorf("auditor model/provider mismatch: got %q/%q want %q/%q",
					got.Rows.Model, got.Rows.Provider, s.Model, s.Provider)
			}
			if got.Rows.Activity == nil || got.Rows.Benchmark == nil {
				t.Errorf("expected both activity and benchmark events")
			}
		})
	}
	if os.Getenv(settleVectorsEnv) != "" {
		if ran != checked || checked == 0 {
			t.Fatalf("auditor ran %d of %d good cases", ran, checked)
		}
		return
	}
	if checked < 20 {
		t.Fatalf("expected at least 20 good cases checked by auditor, got %d", checked)
	}

	// Prove the auditor harness genuinely quarantines a tampered record.
	// Build the case inside the subtest so it runs standalone with -run.
	t.Run("tampered_record_quarantined", func(t *testing.T) {
		s, row, provider := firstGoodVector(t)
		ask, reason := Compose(&s, row, provider)
		if reason != "" || ask == nil {
			t.Fatalf("Compose failed: reason=%q", reason)
		}
		tampered := bytes.Replace(
			ask.Settle.Full,
			[]byte(`\"finalized_input_tokens\":100`),
			[]byte(`\"finalized_input_tokens\":101`),
			1,
		)
		if bytes.Equal(tampered, ask.Settle.Full) {
			t.Fatalf("failed to mutate test record")
		}
		got, alerts := runAuditorOnRecord(t, row, ask, tampered, ask.Settle.Origin)
		if got.Unwritable == "" || got.Rows != nil {
			t.Fatalf("expected auditor to reject tampered record, got unwritable=%q rows=%v", got.Unwritable, got.Rows)
		}
		if len(alerts) == 0 {
			t.Errorf("expected quarantine alert for tampered record")
		}
	})
}

func firstGoodVector(t *testing.T) (Settle, store.SettleRow, string) {
	t.Helper()
	for _, c := range loadCheckedInSettleCases(t) {
		if c.Expect.Ask != nil {
			if c.Settle == nil {
				t.Fatalf("accepted vector %q missing settle", c.Name)
			}
			return c.Settle.toSettle(), c.Row.toSettleRow(t), c.ProviderName
		}
	}
	t.Fatal("no good vector found")
	return Settle{}, store.SettleRow{}, ""
}

func rewritePayloadField(t *testing.T, row store.SettleRow, key string, val any, drop bool) store.SettleRow {
	t.Helper()
	tree, err := pyjson.Decode([]byte(row.Payload.StringVal))
	if err != nil {
		t.Fatalf("decode payload: %v", err)
	}
	src := tree.(pyjson.Object)
	out := make(pyjson.Object, 0, len(src)+1)
	replaced := false
	for _, m := range src {
		if m.Key == key {
			if !drop {
				out = append(out, pyjson.Member{Key: key, Value: val})
				replaced = true
			}
			continue
		}
		out = append(out, m)
	}
	if !drop && !replaced {
		out = append(out, pyjson.Member{Key: key, Value: val})
	}
	canon, err := pyjson.Canonical(out)
	if err != nil {
		t.Fatalf("encode canonical payload: %v", err)
	}
	row.Payload = spanner.NullString{StringVal: string(canon), Valid: true}
	return row
}

func TestComposeGoBoundaryRules(t *testing.T) {
	baseSettle, baseRow, baseProvider := firstGoodVector(t)

	t.Run("nil_settle", func(t *testing.T) {
		if ask, reason := Compose(nil, baseRow, baseProvider); ask != nil || reason != ReasonUnrecordable {
			t.Fatalf("got ask=%v reason=%q, want nil / %q", ask, reason, ReasonUnrecordable)
		}
	})

	t.Run("provider_display_name", func(t *testing.T) {
		for _, bad := range []string{"", string([]byte{0xff, 0xfe})} {
			s := baseSettle
			if ask, reason := Compose(&s, baseRow, bad); ask != nil || reason != ReasonNoProviderName {
				t.Errorf("provider=%q: got ask=%v reason=%q, want %q", bad, ask, reason, ReasonNoProviderName)
			}
		}
	})

	t.Run("non_settle_lease_mark", func(t *testing.T) {
		r := rewritePayloadField(t, baseRow, "lease_mark", "settle,heartbeat", false)
		r.LeaseMark = spanner.NullString{StringVal: "settle,heartbeat", Valid: true}
		s := baseSettle
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonNotMarked {
			t.Fatalf("got ask=%v reason=%q, want %q", ask, reason, ReasonNotMarked)
		}
	})

	t.Run("settle_and_heartbeats_lease_mark", func(t *testing.T) {
		r := rewritePayloadField(t, baseRow, "lease_mark", marks.SettlesAndHeartbeats, false)
		r.LeaseMark = spanner.NullString{StringVal: marks.SettlesAndHeartbeats, Valid: true}
		s := baseSettle
		ask, reason := Compose(&s, r, baseProvider)
		if ask == nil || reason != "" {
			t.Fatalf("got ask=%v reason=%q, want acceptance", ask, reason)
		}
		var full struct {
			Authorization struct {
				Payload string `json:"payload"`
			} `json:"authorization"`
		}
		if err := json.Unmarshal(ask.Settle.Full, &full); err != nil {
			t.Fatalf("decode full record: %v", err)
		}
		if !strings.Contains(full.Authorization.Payload, `"lease_mark":"settle,hb"`) {
			t.Fatalf("settled payload did not carry second mark: %s", full.Authorization.Payload)
		}
	})

	t.Run("lease_mark_column_payload_mismatch", func(t *testing.T) {
		for _, pair := range []struct {
			name    string
			col     string
			payload string
		}{
			{"settle_col_hb_payload", marks.Settles, marks.SettlesAndHeartbeats},
			{"hb_col_settle_payload", marks.SettlesAndHeartbeats, marks.Settles},
		} {
			r := rewritePayloadField(t, baseRow, "lease_mark", pair.payload, false)
			r.LeaseMark = spanner.NullString{StringVal: pair.col, Valid: true}
			s := baseSettle
			if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonNotAsWritten {
				t.Errorf("%s: got ask=%v reason=%q, want %q", pair.name, ask, reason, ReasonNotAsWritten)
			}
		}
	})

	t.Run("ticket_id_and_generation_id_mismatch", func(t *testing.T) {
		s := baseSettle
		s.AuthorizationID = "gwa-other"
		if ask, reason := Compose(&s, baseRow, baseProvider); ask != nil || reason != ReasonNotTickets {
			t.Errorf("auth mismatch: got ask=%v reason=%q, want %q", ask, reason, ReasonNotTickets)
		}
		s = baseSettle
		s.GenerationID = "gen-00000000000000000000000000000000"
		if ask, reason := Compose(&s, baseRow, baseProvider); ask != nil || reason != ReasonNotTickets {
			t.Errorf("gen mismatch: got ask=%v reason=%q, want %q", ask, reason, ReasonNotTickets)
		}
	})

	t.Run("unrecordable_settle_fields", func(t *testing.T) {
		cases := []struct {
			name   string
			mutate func(*Settle)
		}{
			{"negative_charge", func(s *Settle) { s.Charge = -1 }},
			{"unknown_route", func(s *Settle) { s.RouteType = "embeddings" }},
			{"streamed_decide", func(s *Settle) { s.RouteType = "decide"; s.Streamed = true }},
			{"short_payload_hash", func(s *Settle) { s.PayloadHash = "abcd" }},
			{"upper_payload_hash", func(s *Settle) { s.PayloadHash = strings.ToUpper(s.PayloadHash) }},
			{"negative_uncached", func(s *Settle) { s.Usage.UncachedInputTokens = -1 }},
			{"negative_output", func(s *Settle) { s.Usage.OutputTokens = -1 }},
			{"negative_cache_read", func(s *Settle) { s.Usage.CacheReadTokens = -1 }},
			{"negative_cache_creation", func(s *Settle) { s.Usage.CacheCreationTokens = -1 }},
			{"negative_reasoning", func(s *Settle) { s.Usage.ReasoningTokens = -1 }},
			{"reasoning_gt_output", func(s *Settle) { s.Usage.ReasoningTokens = s.Usage.OutputTokens + 1 }},
			{"total_prompt_mismatch", func(s *Settle) { s.Usage.TotalPromptTokens++ }},
			{"overflow_uncached_plus_cache_read", func(s *Settle) {
				s.Usage.UncachedInputTokens = math.MaxInt64
				s.Usage.CacheReadTokens = 1
				s.Usage.CacheCreationTokens = 0
				s.Usage.TotalPromptTokens = math.MaxInt64
			}},
			{"overflow_sum_plus_cache_creation", func(s *Settle) {
				s.Usage.UncachedInputTokens = math.MaxInt64 - 1
				s.Usage.CacheReadTokens = 1
				s.Usage.CacheCreationTokens = 1
				s.Usage.TotalPromptTokens = math.MaxInt64
			}},
		}
		for _, tc := range cases {
			s := baseSettle
			tc.mutate(&s)
			if ask, reason := Compose(&s, baseRow, baseProvider); ask != nil || reason != ReasonUnrecordable {
				t.Errorf("%s: got ask=%v reason=%q, want %q", tc.name, ask, reason, ReasonUnrecordable)
			}
		}
	})

	t.Run("let_in_provider_mismatch", func(t *testing.T) {
		s := baseSettle
		s.Provider = "wrong-provider"
		if ask, reason := Compose(&s, baseRow, baseProvider); ask != nil || reason != ReasonNotLetIn {
			t.Fatalf("got ask=%v reason=%q, want %q", ask, reason, ReasonNotLetIn)
		}
	})

	t.Run("let_in_identity_over_128_runes", func(t *testing.T) {
		// Admit a 128-rune endpoint (accepted) and a 129-rune endpoint (refused
		// only by letIn's 128-rune length check, since the row admits it and
		// endpoint == model+"@"+provider+"/prepaid" holds).
		withAdmittedModel := func(model string) (Settle, store.SettleRow) {
			ep := model + "@" + baseRow.Provider + "/prepaid"
			prices := fmt.Sprintf(
				`{"candidates":[{"endpoint_id":%q,"price_history_version":1,"rates":{"cache_creation_micro_per_million":1250000,"cached_input_micro_per_million":500000,"input_micro_per_million":1000000,"output_micro_per_million":2000000},"request_fee_micro":0,"rounding":"half_up_per_million","tiers":[]}],"kind":"endpoint","v":1}`,
				ep,
			)
			r := baseRow
			r.ModelID = model
			r.PricingSnapshot = spanner.NullString{StringVal: prices, Valid: true}
			r = rewritePayloadField(t, r, "model_id", model, false)
			r = rewritePayloadField(t, r, "endpoint_id", ep, false)
			r = rewritePayloadField(t, r, "candidate_model_ids", []any{model}, false)
			r = rewritePayloadField(t, r, "candidate_endpoint_ids", []any{ep}, false)
			r = rewritePayloadField(t, r, "pricing_snapshot", prices, false)
			s := baseSettle
			s.Model = model
			s.Endpoint = ep
			return s, r
		}
		// Endpoint length = len(model) + 1 + len(provider) + len("/prepaid").
		suffixLen := 1 + len(baseRow.Provider) + len("/prepaid")
		sAt128, rAt128 := withAdmittedModel(strings.Repeat("m", 128-suffixLen))
		if len(sAt128.Endpoint) != 128 {
			t.Fatalf("expected 128-rune endpoint, got %d", len(sAt128.Endpoint))
		}
		if ask, reason := Compose(&sAt128, rAt128, baseProvider); ask == nil || reason != "" {
			t.Fatalf("endpoint at 128 runes: got ask=%v reason=%q, want acceptance", ask, reason)
		}
		sOver128, rOver128 := withAdmittedModel(strings.Repeat("m", 129-suffixLen))
		if len(sOver128.Endpoint) != 129 {
			t.Fatalf("expected 129-rune endpoint, got %d", len(sOver128.Endpoint))
		}
		if ask, reason := Compose(&sOver128, rOver128, baseProvider); ask != nil || reason != ReasonNotLetIn {
			t.Fatalf("endpoint over 128 runes: got ask=%v reason=%q, want %q", ask, reason, ReasonNotLetIn)
		}
	})

	t.Run("admitted_key_and_fingerprint_bounds", func(t *testing.T) {
		// 256-rune idempotency key is accepted; 257 runes, empty, whitespace-padded
		// and malformed fingerprint are refused as not_as_written.
		okKey := strings.Repeat("k", 256)
		rOK := rewritePayloadField(t, baseRow, "idempotency_key", okKey, false)
		s := baseSettle
		if ask, reason := Compose(&s, rOK, baseProvider); ask == nil || reason != "" {
			t.Fatalf("256-rune key should pass, got reason=%q", reason)
		}
		for name, badKey := range map[string]string{
			"empty":         "",
			"leading_space": " idem",
			"trailing_ctrl": "idem\x1f",
			"over_256":      strings.Repeat("k", 257),
		} {
			r := rewritePayloadField(t, baseRow, "idempotency_key", badKey, false)
			if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonNotAsWritten {
				t.Errorf("key %s: got ask=%v reason=%q, want %q", name, ask, reason, ReasonNotAsWritten)
			}
		}
		for name, badFP := range map[string]string{
			"short": strings.Repeat("a", 63),
			"upper": strings.Repeat("A", 64),
		} {
			r := rewritePayloadField(t, baseRow, "idempotency_fingerprint", badFP, false)
			r.IdempotencyFingerprint = spanner.NullString{StringVal: badFP, Valid: true}
			if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonNotAsWritten {
				t.Errorf("fingerprint %s: got ask=%v reason=%q, want %q", name, ask, reason, ReasonNotAsWritten)
			}
		}
	})

	t.Run("row_negative_estimate_empty_lease_and_invalid_utf8", func(t *testing.T) {
		s := baseSettle
		rNeg := rewritePayloadField(t, baseRow, "estimated_microdollars", int64(-1), false)
		rNeg.EstimatedMicrodollars = -1
		if ask, reason := Compose(&s, rNeg, baseProvider); ask != nil || reason != ReasonNotAsWritten {
			t.Errorf("negative estimate: got ask=%v reason=%q, want %q", ask, reason, ReasonNotAsWritten)
		}
		rLease := baseRow
		rLease.LeaseID = spanner.NullString{StringVal: "", Valid: true}
		if ask, reason := Compose(&s, rLease, baseProvider); ask != nil || reason != ReasonNotAsWritten {
			t.Errorf("empty lease_id: got ask=%v reason=%q, want %q", ask, reason, ReasonNotAsWritten)
		}
		rUTF8 := baseRow
		rUTF8.Payload = spanner.NullString{StringVal: string([]byte{0xff}), Valid: true}
		if ask, reason := Compose(&s, rUTF8, baseProvider); ask != nil || reason != ReasonNotAsWritten {
			t.Errorf("invalid utf8 payload: got ask=%v reason=%q, want %q", ask, reason, ReasonNotAsWritten)
		}
	})

	t.Run("full_record_max_bytes_exact_boundary", func(t *testing.T) {
		// Adding N ASCII bytes to a tag value adds 3*N bytes to full_record_v1
		// (authorization, generation and activity payloads), while adding 1 ASCII
		// byte to app_owner_user_id adds exactly 1 byte (authorization payload only).
		s := baseSettle
		rProbe := rewritePayloadField(t, baseRow, "tags", pyjson.Object{{Key: "pad", Value: "a"}}, false)
		askProbe, reason := Compose(&s, rProbe, baseProvider)
		if reason != "" || askProbe == nil {
			t.Fatalf("probe compose failed: %q", reason)
		}
		rem := FullRecordMaxBytes - len(askProbe.Settle.Full)
		tagAdd := rem / 3
		ownerAdd := rem % 3

		rExact := rewritePayloadField(t, baseRow, "tags", pyjson.Object{{Key: "pad", Value: strings.Repeat("a", 1+tagAdd)}}, false)
		rExact = rewritePayloadField(t, rExact, "app_owner_user_id", strings.Repeat("b", ownerAdd), false)
		var exactStats recordBuildStats
		askExact, reason := composeWithStats(&s, rExact, baseProvider, &exactStats)
		if reason != "" || askExact == nil {
			t.Fatalf("at exact bound: got reason=%q", reason)
		}
		if len(askExact.Settle.Full) != FullRecordMaxBytes {
			t.Fatalf("expected exact length %d, got %d", FullRecordMaxBytes, len(askExact.Settle.Full))
		}
		if exactStats.payloadsBuilt != 5 {
			t.Fatalf("at exact bound: built %d payloads, want 5", exactStats.payloadsBuilt)
		}

		rOver := rewritePayloadField(t, rExact, "app_owner_user_id", strings.Repeat("b", ownerAdd+1), false)
		var overStats recordBuildStats
		if askOver, reason := composeWithStats(&s, rOver, baseProvider, &overStats); askOver != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("1 byte past bound: got ask!=nil=%v reason=%q, want %q", askOver != nil, reason, ReasonRecordTooLarge)
		}
		if overStats.payloadsBuilt != 0 || overStats.bytesBuilt != 0 {
			t.Fatalf("1 byte past bound built before refusing: payloads=%d bytes=%d", overStats.payloadsBuilt, overStats.bytesBuilt)
		}
	})

	t.Run("full_record_wide_tags_stopped_before_building", func(t *testing.T) {
		s := baseSettle
		const tagCount = 10000
		tags := make(pyjson.Object, tagCount)
		val := strings.Repeat("x", 100)
		for i := range tags {
			tags[i] = pyjson.Member{Key: fmt.Sprintf("k%05d", i), Value: val}
		}
		rWide := rewritePayloadField(t, baseRow, "tags", tags, false)
		var stats recordBuildStats
		ask, reason := composeWithStats(&s, rWide, baseProvider, &stats)
		if ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("wide tags: got ask!=nil=%v reason=%q, want %q", ask != nil, reason, ReasonRecordTooLarge)
		}
		if stats.payloadsBuilt != 0 || stats.bytesBuilt != 0 {
			t.Fatalf("wide tags built before refusing: payloads=%d bytes=%d", stats.payloadsBuilt, stats.bytesBuilt)
		}
		if stats.tagEntriesSized >= tagCount {
			t.Fatalf("wide tags sized all %d entries instead of stopping at the limit", stats.tagEntriesSized)
		}
	})

	t.Run("full_record_large_tag_values_stopped_before_building", func(t *testing.T) {
		// Within the streaming object-member limit, large tag values still stop
		// during size estimation before any payload is built.
		s := baseSettle
		const tagCount = 50
		tags := make(pyjson.Object, tagCount)
		val := strings.Repeat("x", 20000)
		for i := range tags {
			tags[i] = pyjson.Member{Key: fmt.Sprintf("k%02d", i), Value: val}
		}
		rLarge := rewritePayloadField(t, baseRow, "tags", tags, false)
		var stats recordBuildStats
		ask, reason := composeWithStats(&s, rLarge, baseProvider, &stats)
		if ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("large tags: got ask!=nil=%v reason=%q, want %q", ask != nil, reason, ReasonRecordTooLarge)
		}
		if stats.payloadsBuilt != 0 || stats.bytesBuilt != 0 {
			t.Fatalf("large tags built before refusing: payloads=%d bytes=%d", stats.payloadsBuilt, stats.bytesBuilt)
		}
		if stats.tagEntriesSized == 0 || stats.tagEntriesSized >= tagCount {
			t.Fatalf("large tags sized %d entries, want between 1 and %d", stats.tagEntriesSized, tagCount-1)
		}
	})

	t.Run("end_of_life_offset_bounds", func(t *testing.T) {
		for _, okText := range []string{
			"2026-10-15T13:59:00+23:59",
			"2026-10-13T14:01:00-23:59",
		} {
			if _, ok := parseEndOfLife(okText); !ok {
				t.Errorf("parseEndOfLife(%q) = false, want true", okText)
			}
		}
		for _, badText := range []string{
			"2026-10-15T14:00:00+24:00",
			"2026-10-13T14:00:00-24:00",
			"2026-10-15T14:01:00+24:01",
			"2026-10-13T13:59:00-24:01",
			"2026-10-15T14:00:00+99:59",
			"2026-10-13T14:00:00-99:59",
		} {
			if _, ok := parseEndOfLife(badText); ok {
				t.Errorf("parseEndOfLife(%q) = true, want false", badText)
			}
		}
	})

	t.Run("quote_no_safe", func(t *testing.T) {
		got := quoteNoSafe("a-b_c.d~e:f@g+h/i j\u00e9")
		want := "a-b_c.d~e%3Af%40g%2Bh%2Fi%20j%C3%A9"
		if got != want {
			t.Fatalf("quoteNoSafe mismatch: got %q want %q", got, want)
		}
	})
}

func TestFullRecordSizeEstimatorVectors(t *testing.T) {
	cases := loadSettleCases(t)
	checked := 0
	ran := 0
	for _, c := range cases {
		if c.Expect.Ask == nil {
			continue
		}
		checked++
		t.Run(c.Name, func(t *testing.T) {
			ran++
			if c.Settle == nil {
				t.Fatalf("accepted vector missing settle")
			}
			row := c.Row.toSettleRow(t)
			s := c.Settle.toSettle()
			open, reason := parseOpenMarkedRow(row)
			if reason != ReasonNone {
				t.Fatalf("parseOpenMarkedRow failed: %q", reason)
			}
			open, ended := endedWith(&s, row, open)
			requestID := "req-" + uuid5Hyphenated(row.AuthorizationID)
			benchID := "bench-" + uuid5Hex(s.GenerationID)
			gotLen, fits := fullRecordV1EncodedLen(
				&s, row, open, s.GenerationID, benchID, ended,
				settledAuthPayloadObject(&s, open, s.GenerationID),
				generationPayloadObject(&s, row, open, c.ProviderName, s.GenerationID, requestID, ended),
				activityPayloadObject(&s, row, open, c.ProviderName, s.GenerationID, requestID, ended),
				benchmarkPayloadObject(&s, row, open, c.ProviderName, benchID, ended),
				FullRecordMaxBytes, nil,
			)
			if !fits || gotLen != len(c.Expect.Ask.Full) {
				t.Errorf("estimated len=%d (fits=%v), want exact %d", gotLen, fits, len(c.Expect.Ask.Full))
			}
		})
	}
	if os.Getenv(settleVectorsEnv) != "" {
		if ran != checked || checked == 0 {
			t.Fatalf("size estimator ran %d of %d good cases", ran, checked)
		}
		return
	}
	if checked < 20 {
		t.Fatalf("expected at least 20 good cases checked by size estimator, got %d", checked)
	}
}

func repeatJSONArray(n int, elem string) string {
	if n == 0 {
		return "[]"
	}
	var b strings.Builder
	b.Grow(n*(len(elem)+1) + 2)
	b.WriteByte('[')
	for i := 0; i < n; i++ {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(elem)
	}
	b.WriteByte(']')
	return b.String()
}

func repeatJSONObject(n int) string {
	var b strings.Builder
	b.Grow(n*10 + 2)
	b.WriteByte('{')
	for i := 0; i < n; i++ {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, `"k%d":1`, i)
	}
	b.WriteByte('}')
	return b.String()
}

func TestWalkRowJSONBounds(t *testing.T) {
	t.Run("array_limit", func(t *testing.T) {
		if got := walkRowJSON(repeatJSONArray(maxRowJSONArrayElements, "0")); got != rowJSONOK {
			t.Fatalf("array at limit %d: got %v, want OK", maxRowJSONArrayElements, got)
		}
		if got := walkRowJSON(repeatJSONArray(maxRowJSONArrayElements+1, "0")); got != rowJSONOverLimit {
			t.Fatalf("array over limit %d: got %v, want OverLimit", maxRowJSONArrayElements+1, got)
		}
		nestedOK := `{"a":` + repeatJSONArray(maxRowJSONArrayElements, "{}") + `}`
		if got := walkRowJSON(nestedOK); got != rowJSONOK {
			t.Fatalf("nested array at limit: got %v, want OK", got)
		}
		nestedOver := `{"a":` + repeatJSONArray(maxRowJSONArrayElements+1, "{}") + `}`
		if got := walkRowJSON(nestedOver); got != rowJSONOverLimit {
			t.Fatalf("nested array over limit: got %v, want OverLimit", got)
		}
	})

	t.Run("object_limit", func(t *testing.T) {
		if got := walkRowJSON(repeatJSONObject(maxRowJSONObjectMembers)); got != rowJSONOK {
			t.Fatalf("object at limit %d: got %v, want OK", maxRowJSONObjectMembers, got)
		}
		if got := walkRowJSON(repeatJSONObject(maxRowJSONObjectMembers + 1)); got != rowJSONOverLimit {
			t.Fatalf("object over limit %d: got %v, want OverLimit", maxRowJSONObjectMembers+1, got)
		}
		nestedOK := `{"tags":` + repeatJSONObject(maxRowJSONObjectMembers) + `}`
		if got := walkRowJSON(nestedOK); got != rowJSONOK {
			t.Fatalf("nested object at limit: got %v, want OK", got)
		}
		nestedOver := `{"tags":` + repeatJSONObject(maxRowJSONObjectMembers+1) + `}`
		if got := walkRowJSON(nestedOver); got != rowJSONOverLimit {
			t.Fatalf("nested object over limit: got %v, want OverLimit", got)
		}
	})

	t.Run("nesting_limit", func(t *testing.T) {
		arrAt := strings.Repeat("[", maxRowJSONDepth) + "1" + strings.Repeat("]", maxRowJSONDepth)
		arrOver := strings.Repeat("[", maxRowJSONDepth+1) + strings.Repeat("]", maxRowJSONDepth+1)
		if got := walkRowJSON(arrAt); got != rowJSONOK {
			t.Fatalf("array nesting at limit %d: got %v, want OK", maxRowJSONDepth, got)
		}
		if got := walkRowJSON(arrOver); got != rowJSONOverLimit {
			t.Fatalf("array nesting over limit %d: got %v, want OverLimit", maxRowJSONDepth+1, got)
		}

		objAt := strings.Repeat(`{"a":`, maxRowJSONDepth-1) + `{"leaf":1}` + strings.Repeat("}", maxRowJSONDepth-1)
		objOver := strings.Repeat(`{"a":`, maxRowJSONDepth) + `{}` + strings.Repeat("}", maxRowJSONDepth)
		if got := walkRowJSON(objAt); got != rowJSONOK {
			t.Fatalf("object nesting at limit %d: got %v, want OK", maxRowJSONDepth, got)
		}
		if got := walkRowJSON(objOver); got != rowJSONOverLimit {
			t.Fatalf("object nesting over limit %d: got %v, want OverLimit", maxRowJSONDepth+1, got)
		}
	})

	t.Run("syntax_and_early_stop", func(t *testing.T) {
		for _, bad := range []string{"", " ", "{", `{"a":`, `{} {}`, `[1,]`} {
			if got := walkRowJSON(bad); got != rowJSONInvalid {
				t.Fatalf("walkRowJSON(%q) = %v, want Invalid", bad, got)
			}
		}
		// Truncated input that already exceeds the limit stops with OverLimit.
		truncatedOver := strings.TrimSuffix(repeatJSONArray(maxRowJSONArrayElements+1, "0"), "]")
		if got := walkRowJSON(truncatedOver); got != rowJSONOverLimit {
			t.Fatalf("truncated over limit: got %v, want OverLimit", got)
		}
	})
}

func TestComposeRowJSONLimitsAtEveryDecodeSite(t *testing.T) {
	baseSettle, baseRow, baseProvider := firstGoodVector(t)

	// Reviewer's example: an otherwise valid marked row with one candidate
	// endpoint whose pricing_snapshot holds 600,000 empty candidate objects
	// (about 1.8 MB of text).
	t.Run("pricing_snapshot_600000_empty_candidates", func(t *testing.T) {
		s := baseSettle
		hugePricing := `{"candidates":` + repeatJSONArray(600_000, "{}") + `,"kind":"endpoint","v":1}`
		r := rewritePayloadField(t, baseRow, "pricing_snapshot", hugePricing, false)
		r.PricingSnapshot = spanner.NullString{StringVal: hugePricing, Valid: true}
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("600k candidates: got ask=%v reason=%q, want %q", ask, reason, ReasonRecordTooLarge)
		}
	})

	// Site 1 (payloadHasLeaseMark): unmarked row whose payload exceeds the
	// object limit and carries no lease_mark. Without the walk, Compose
	// returns ReasonNotMarked instead of ReasonRecordTooLarge.
	t.Run("site_payload_has_lease_mark", func(t *testing.T) {
		s := baseSettle
		r := baseRow
		r.LeaseMark = spanner.NullString{}
		r.Payload = spanner.NullString{StringVal: repeatJSONObject(maxRowJSONObjectMembers + 1), Valid: true}
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("unmarked over-limit payload: got ask=%v reason=%q, want %q", ask, reason, ReasonRecordTooLarge)
		}
	})

	// Site 2 (rowHasEndedShape): settled marked row whose payload carries
	// settled:true and an over-limit array. Without the walk, Compose returns
	// ReasonSettled instead of ReasonRecordTooLarge.
	t.Run("site_row_has_ended_shape", func(t *testing.T) {
		s := baseSettle
		r := baseRow
		r.Settled = true
		r.FinalizationOutcome = spanner.NullString{StringVal: "settled", Valid: true}
		r.FinalizedCostMicrodollars = spanner.NullInt64{Int64: 100, Valid: true}
		r.Payload = spanner.NullString{
			StringVal: `{"settled":true,"items":` + repeatJSONArray(maxRowJSONArrayElements+1, "0") + `}`,
			Valid:     true,
		}
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("settled over-limit payload: got ask=%v reason=%q, want %q", ask, reason, ReasonRecordTooLarge)
		}
	})

	// Site 3 (parseOpenMarkedRow): open marked row whose tags object has one
	// more entry than maxRowJSONObjectMembers while total bytes stay well
	// under FullRecordMaxBytes and pricing_snapshot stays tiny. Without the
	// walk, Compose accepts the row.
	t.Run("site_parse_open_marked_row", func(t *testing.T) {
		s := baseSettle
		tags := make(pyjson.Object, maxRowJSONObjectMembers+1)
		for i := range tags {
			tags[i] = pyjson.Member{Key: fmt.Sprintf("k%03d", i), Value: "a"}
		}
		r := rewritePayloadField(t, baseRow, "tags", tags, false)
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("open over-limit payload: got ask!=nil=%v reason=%q, want %q", ask != nil, reason, ReasonRecordTooLarge)
		}
	})

	// Site 4 (candidatesValid): open marked row whose payload is within limits
	// while pricing_snapshot holds one more candidate than
	// maxRowJSONArrayElements. Without the walk, Compose returns
	// ReasonNotAsWritten instead of ReasonRecordTooLarge.
	t.Run("site_candidates_valid_pricing_snapshot", func(t *testing.T) {
		s := baseSettle
		overPricing := `{"candidates":` + repeatJSONArray(maxRowJSONArrayElements+1, "{}") + `,"kind":"endpoint","v":1}`
		r := rewritePayloadField(t, baseRow, "pricing_snapshot", overPricing, false)
		r.PricingSnapshot = spanner.NullString{StringVal: overPricing, Valid: true}
		if ask, reason := Compose(&s, r, baseProvider); ask != nil || reason != ReasonRecordTooLarge {
			t.Fatalf("over-limit pricing snapshot: got ask=%v reason=%q, want %q", ask, reason, ReasonRecordTooLarge)
		}
	})
}

func TestComposeMarkedRowsV1Compatibility(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", "marked_rows_v1.json"))
	if err != nil {
		t.Fatalf("read marked_rows_v1.json: %v", err)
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
		t.Fatalf("decode marked_rows_v1.json: %v", err)
	}
	if len(cases) < 50 {
		t.Fatalf("expected at least 50 cases, got %d", len(cases))
	}

	var accepted, notMarked, notTickets int
	for _, c := range cases {
		switch {
		case c.Columns.Mark == nil || !marks.HasSettles(*c.Columns.Mark):
			notMarked++
		case c.Columns.Nonce == nil || *c.Columns.Nonce == "":
			notTickets++
		default:
			accepted++
		}
		t.Run(c.Name, func(t *testing.T) {
			col := c.Columns
			payload := c.Payload
			row := store.SettleRow{
				AuthorizationID:           col.ID,
				WorkspaceID:               col.Workspace,
				KeyHash:                   col.Key,
				ReservationID:             toNullString(col.Reservation),
				ModelID:                   col.Model,
				Provider:                  col.Provider,
				UsageType:                 col.Usage,
				EstimatedMicrodollars:     col.Estimate,
				Settled:                   col.Settled,
				CreatedAt:                 col.Created.UTC(),
				Payload:                   spanner.NullString{StringVal: payload, Valid: true},
				IdempotencyFingerprint:    toNullString(col.Fingerprint),
				FinalizationOutcome:       toNullString(col.Outcome),
				FinalizedCostMicrodollars: toNullInt64(col.Cost),
				PricingSnapshot:           toNullString(col.Prices),
				StageDBootKid:             toNullString(col.Boot),
				InvocationNonce:           toNullString(col.Nonce),
				GatewayRequestID:          toNullString(col.Request),
				FinalizedGenerationID:     toNullString(col.Generation),
				LeaseMark:                 toNullString(col.Mark),
				LeaseID:                   spanner.NullString{StringVal: "lease-1", Valid: true},
			}
			nonce := ""
			if col.Nonce != nil {
				nonce = *col.Nonce
			}
			resID := ""
			if col.Reservation != nil {
				resID = *col.Reservation
			}
			var markedPayload struct {
				StageDReason string `json:"stage_d_reason"`
			}
			_ = json.Unmarshal([]byte(payload), &markedPayload)
			s := Settle{
				AuthorizationID: col.ID,
				GenerationID:    gwauth.GenerationID(col.ID),
				WorkspaceID:     col.Workspace,
				KeyHash:         col.Key,
				ReservationID:   resID,
				InvocationNonce: nonce,
				Endpoint:        col.Model + "@" + col.Provider + "/prepaid",
				Model:           col.Model,
				Provider:        col.Provider,
				RouteType:       "chat.completions",
				Streamed:        markedPayload.StageDReason == gwauth.StageDOK,
				Usage: billingv1.NormalizedUsage{
					UncachedInputTokens: 40,
					TotalPromptTokens:   40,
					OutputTokens:        30,
				},
				Charge:      100,
				PayloadHash: strings.Repeat("a", 64),
				Expires:     1791979440,
			}

			ask, reason := Compose(&s, row, "Fixture Provider")
			switch {
			case col.Mark == nil || !marks.HasSettles(*col.Mark):
				if ask != nil || reason != ReasonNotMarked {
					t.Fatalf("got ask=%v reason=%q, want %q", ask, reason, ReasonNotMarked)
				}
			case nonce == "":
				if ask != nil || reason != ReasonNotTickets {
					t.Fatalf("got ask=%v reason=%q, want %q", ask, reason, ReasonNotTickets)
				}
			default:
				if ask == nil || reason != "" {
					t.Fatalf("expected acceptance for marked_rows_v1 case, got reason=%q", reason)
				}
				if ask.Settle.Row.Admission != c.Admission {
					t.Errorf("admission mismatch: got %q want %q", ask.Settle.Row.Admission, c.Admission)
				}
			}
		})
	}
	if accepted < 70 || notMarked < 2 || notTickets < 2 {
		t.Fatalf("unexpected split: accepted=%d notMarked=%d notTickets=%d", accepted, notMarked, notTickets)
	}
}

func TestParseOpenMarkedRowLeasedNotStreaming(t *testing.T) {
	cases := loadCheckedInSettleCases(t)
	var base *settleCase
	for i := range cases {
		if cases[i].Name == "leased_not_streaming_chat" {
			base = &cases[i]
			break
		}
	}
	if base == nil {
		t.Fatal("missing leased_not_streaming_chat vector")
	}
	s := base.Settle.toSettle()
	row := base.Row.toSettleRow(t)

	// Valid leased_not_streaming row with mark "settle" is accepted.
	ask, reason := Compose(&s, row, "Fixture Provider")
	if ask == nil || reason != "" {
		t.Fatalf("leased_not_streaming + settle: got ask=%v reason=%q, want accepted", ask, reason)
	}

	// leased_not_streaming with second mark "settle,hb" is ReasonNotAsWritten.
	secondMark := row
	secondMark.LeaseMark = spanner.NullString{StringVal: marks.SettlesAndHeartbeats, Valid: true}
	secondMark.Payload = spanner.NullString{
		StringVal: strings.Replace(row.Payload.StringVal, `"lease_mark":"settle"`, `"lease_mark":"settle,hb"`, 1),
		Valid:     true,
	}
	if gotAsk, gotReason := Compose(&s, secondMark, "Fixture Provider"); gotAsk != nil || gotReason != ReasonNotAsWritten {
		t.Fatalf("leased_not_streaming + settle,hb: got ask=%v reason=%q, want %q", gotAsk, gotReason, ReasonNotAsWritten)
	}

	// Plain not_streaming with mark "settle" stays refused as ReasonNotAsWritten.
	plainNS := row
	plainNS.Payload = spanner.NullString{
		StringVal: strings.Replace(
			row.Payload.StringVal,
			`"stage_d_reason":"`+gwauth.StageDLeasedNotStreaming+`"`,
			`"stage_d_reason":"not_streaming"`,
			1,
		),
		Valid: true,
	}
	if gotAsk, gotReason := Compose(&s, plainNS, "Fixture Provider"); gotAsk != nil || gotReason != ReasonNotAsWritten {
		t.Fatalf("not_streaming + settle: got ask=%v reason=%q, want %q", gotAsk, gotReason, ReasonNotAsWritten)
	}
}

func TestParseOpenMarkedRowLeasedMessages(t *testing.T) {
	cases := loadCheckedInSettleCases(t)
	for _, tc := range []struct {
		name         string
		providerName string
		wantStreamed bool
		wantCharge   int64
	}{
		{"leased_messages_stream_includes_cache", "Fixture Provider", true, 253},
		{"leased_messages_non_stream_includes_cache", "Fixture Provider", false, 253},
		{"leased_messages_stream_excludes_cache", "Anthropic", true, 319},
		{"leased_messages_non_stream_excludes_cache", "Anthropic", false, 319},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var base *settleCase
			for i := range cases {
				if cases[i].Name == tc.name {
					base = &cases[i]
					break
				}
			}
			if base == nil {
				t.Fatalf("missing %s vector", tc.name)
			}
			s := base.Settle.toSettle()
			if s.RouteType != "messages" || s.Streamed != tc.wantStreamed || s.Charge != tc.wantCharge {
				t.Fatalf("settle = {route:%q streamed:%v charge:%d}, want messages/%v/%d",
					s.RouteType, s.Streamed, s.Charge, tc.wantStreamed, tc.wantCharge)
			}
			row := base.Row.toSettleRow(t)

			// Valid leased_messages row with mark "settle" is accepted.
			ask, reason := Compose(&s, row, tc.providerName)
			if ask == nil || reason != "" {
				t.Fatalf("leased_messages + settle: got ask=%v reason=%q, want accepted", ask, reason)
			}
			if ask.Settle.Charge != tc.wantCharge {
				t.Fatalf("ask.Settle.Charge = %d, want %d", ask.Settle.Charge, tc.wantCharge)
			}

			// leased_messages with second mark "settle,hb" is ReasonNotAsWritten.
			secondMark := row
			secondMark.LeaseMark = spanner.NullString{StringVal: marks.SettlesAndHeartbeats, Valid: true}
			secondMark.Payload = spanner.NullString{
				StringVal: strings.Replace(row.Payload.StringVal, `"lease_mark":"settle"`, `"lease_mark":"settle,hb"`, 1),
				Valid:     true,
			}
			if gotAsk, gotReason := Compose(&s, secondMark, tc.providerName); gotAsk != nil || gotReason != ReasonNotAsWritten {
				t.Fatalf("leased_messages + settle,hb: got ask=%v reason=%q, want %q", gotAsk, gotReason, ReasonNotAsWritten)
			}

			// Plain route reason with mark "settle" stays refused as ReasonNotAsWritten.
			plainRoute := row
			plainRoute.Payload = spanner.NullString{
				StringVal: strings.Replace(
					row.Payload.StringVal,
					`"stage_d_reason":"`+gwauth.StageDLeasedMessages+`"`,
					`"stage_d_reason":"route"`,
					1,
				),
				Valid: true,
			}
			if gotAsk, gotReason := Compose(&s, plainRoute, tc.providerName); gotAsk != nil || gotReason != ReasonNotAsWritten {
				t.Fatalf("route + settle: got ask=%v reason=%q, want %q", gotAsk, gotReason, ReasonNotAsWritten)
			}
		})
	}
}

// TestOurMonitorsRowsAreTheRouters: a settle that says something of a request
// with the monitor's tag goes to the router, which marks its records. Without a
// word of it the row is made here, as before, and so is one with another tag.
func TestOurMonitorsRowsAreTheRouters(t *testing.T) {
	compose := func(name string, says bool) Reason {
		for _, c := range loadSettleCases(t) {
			if c.Name != name {
				continue
			}
			s := c.Settle.toSettle()
			if s.Activity != nil {
				t.Fatalf("%s says something already", name)
			}
			if says {
				s.Activity = &Activity{App: "Example App", FinishReason: "stop", ElapsedMS: 1}
			}
			ask, reason := Compose(&s, c.Row.toSettleRow(t), c.ProviderName)
			if (ask == nil) != (reason != ReasonNone) {
				t.Fatalf("%s: ask %v, reason %q", name, ask, reason)
			}
			return reason
		}
		t.Fatalf("no case %s", name)
		return ""
	}
	for _, v := range []struct {
		name string
		says bool
		want Reason
	}{
		{"synthetic_monitoring_tag", false, ReasonNone}, {"synthetic_monitoring_tag", true, ReasonMonitors},
		{"responses_stream_all_optionals", false, ReasonNone}, {"responses_stream_all_optionals", true, ReasonNone},
	} {
		if got := compose(v.name, v.says); got != v.want {
			t.Errorf("%s, says something %v: %q, want %q", v.name, v.says, got, v.want)
		}
	}
}
