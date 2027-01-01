package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"net/http/httptest"
	"net/textproto"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/asyncsettle"
	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	settleDiffPrefix     = "<3>fastpath.settle_differs "
	settleMembersPrefix  = "<3>fastpath.settle_record_members "
	competingConflict409 = `{"error":{"code":409,"message":"Settlement intent already exists with a different payload","source":"router","type":"conflict"}}`
	defaultRefusalBody   = `{"error":{"code":400,"message":"refused","type":"bad_request"}}`
)

type settleVectorCase struct {
	Name         string                    `json:"name"`
	Body         string                    `json:"body"`
	Rules        settleVectorRules         `json:"rules"`
	Now          int64                     `json:"now"`
	Row          settleVectorRow           `json:"row"`
	Settle       *settleVectorRead         `json:"settle"`
	ProviderName string                    `json:"provider_name"`
	Expect       settleVectorExp           `json:"expect"`
	Mode         string                    `json:"mode,omitempty"`
	LiveEndpoint *settleVectorLiveEndpoint `json:"live_endpoint,omitempty"`
	Policy       *settleVectorPolicy       `json:"policy,omitempty"`
}

type settleVectorLiveEndpoint struct {
	State    string                    `json:"state"`
	Endpoint *routingsnapshot.Endpoint `json:"endpoint,omitempty"`
}

type settleVectorPolicy struct {
	AdmissionEnabled            bool     `json:"admission_enabled"`
	AdmissionWorkspaces         []string `json:"admission_workspaces,omitempty"`
	AdmissionExcludedWorkspaces []string `json:"admission_excluded_workspaces,omitempty"`
}

type settleVectorRules struct {
	Keys          []settleVectorKey `json:"keys"`
	JournalRegion string            `json:"journal_region"`
	Epoch         int64             `json:"epoch"`
	Decide        bool              `json:"decide"`
}

type settleVectorKey struct {
	Kid       string `json:"kid"`
	PublicKey string `json:"public_key"`
	Issuer    string `json:"issuer"`
	Audience  string `json:"audience"`
}

type settleVectorRow struct {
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

type settleVectorRead struct {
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
	Activity        json.RawMessage           `json:"activity"`
}

type settleVectorExp struct {
	Ask          *settleVectorAsk     `json:"ask"`
	Refusal      *settleVectorRefusal `json:"refusal"`
	GoPassReason string               `json:"go_pass_reason,omitempty"`
}

type settleVectorAsk struct {
	FrontDoorBody string            `json:"frontdoor_body"`
	Envelope      string            `json:"envelope"`
	Row           settleVectorRowOf `json:"row"`
	Charge        int64             `json:"charge"`
	Full          string            `json:"full"`
	FullSHA256    string            `json:"full_sha256"`
	Money         string            `json:"money"`
	Origin        string            `json:"origin"`
	Won           string            `json:"won"`
}

type settleVectorRowOf struct {
	Admission string `json:"Admission"`
	Lease     string `json:"Lease"`
	EndOfLife string `json:"EndOfLife"`
}

type settleVectorRefusal struct {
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

func decodeSettleVectors(path string) ([]settleVectorCase, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var cases []settleVectorCase
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&cases); err != nil {
		return nil, err
	}
	return cases, nil
}

var loadedSettleVectors = sync.OnceValues(func() ([]settleVectorCase, error) {
	return decodeSettleVectors(filepath.Join("..", "..", "testdata", "edge_settles_v1.json"))
})

func checkedInSettleVectors(t *testing.T) []settleVectorCase {
	t.Helper()
	cases, err := loadedSettleVectors()
	if err != nil {
		t.Fatal(err)
	}
	if len(cases) < 100 {
		t.Fatalf("expected at least 100 settle vectors, got %d", len(cases))
	}
	return cases
}

func settleVectors(t *testing.T) []settleVectorCase {
	t.Helper()
	if path := os.Getenv(settleVectorsEnv); path != "" {
		cases, err := decodeSettleVectors(path)
		if err != nil {
			t.Fatal(err)
		}
		if len(cases) == 0 {
			t.Fatalf("expected at least 1 settle vector in %s, got 0", path)
		}
		return cases
	}
	return checkedInSettleVectors(t)
}

func settleVectorNamed(t *testing.T, name string) settleVectorCase {
	t.Helper()
	for _, c := range checkedInSettleVectors(t) {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("no settle vector named %q", name)
	return settleVectorCase{}
}

func (v settleVectorRow) toSettleRow(t *testing.T) store.SettleRow {
	t.Helper()
	ns := func(s *string) spanner.NullString {
		if s == nil {
			return spanner.NullString{}
		}
		return spanner.NullString{StringVal: *s, Valid: true}
	}
	ni := func(n *int64) spanner.NullInt64 {
		if n == nil {
			return spanner.NullInt64{}
		}
		return spanner.NullInt64{Int64: *n, Valid: true}
	}
	nt := func(s *string) spanner.NullTime {
		if s == nil {
			return spanner.NullTime{}
		}
		at, err := time.Parse(time.RFC3339Nano, *s)
		if err != nil {
			t.Fatalf("parse timestamp %q: %v", *s, err)
		}
		return spanner.NullTime{Time: at.UTC(), Valid: true}
	}
	created, err := time.Parse(time.RFC3339Nano, v.CreatedAt)
	if err != nil {
		t.Fatalf("parse created_at %q: %v", v.CreatedAt, err)
	}
	return store.SettleRow{
		AuthorizationID:           v.AuthorizationID,
		WorkspaceID:               v.WorkspaceID,
		KeyHash:                   v.KeyHash,
		ReservationID:             ns(v.ReservationID),
		ModelID:                   v.ModelID,
		Provider:                  v.Provider,
		UsageType:                 v.UsageType,
		EstimatedMicrodollars:     v.EstimatedMicrodollars,
		Settled:                   v.Settled,
		CreatedAt:                 created.UTC(),
		Payload:                   ns(v.Payload),
		IdempotencyFingerprint:    ns(v.IdempotencyFingerprint),
		FinalizationOutcome:       ns(v.FinalizationOutcome),
		FinalizedCostMicrodollars: ni(v.FinalizedCostMicrodollars),
		StartedAt:                 nt(v.StartedAt),
		HeartbeatSeq:              ni(v.HeartbeatSeq),
		HeartbeatAt:               nt(v.HeartbeatAt),
		HeartbeatHash:             ns(v.HeartbeatHash),
		SelectedEndpointID:        ns(v.SelectedEndpointID),
		DeliveredUsage:            ns(v.DeliveredUsage),
		PricingSnapshot:           ns(v.PricingSnapshot),
		StageDBootKid:             ns(v.StageDBootKid),
		InvocationNonce:           ns(v.InvocationNonce),
		GatewayRequestID:          ns(v.GatewayRequestID),
		ZeroReapAt:                nt(v.ZeroReapAt),
		FinalizedGenerationID:     ns(v.FinalizedGenerationID),
		LeaseMark:                 ns(v.LeaseMark),
		LeaseID:                   ns(v.LeaseID),
	}
}

func (v settleVectorRead) toAsyncSettle() asyncsettle.Settle {
	return asyncsettle.Settle{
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
	}
}

func (r settleVectorRules) toAsyncRules() asyncsettle.Rules {
	keys := make([]asyncsettle.Key, len(r.Keys))
	for i, k := range r.Keys {
		keys[i] = asyncsettle.Key{Kid: k.Kid, PublicKey: k.PublicKey, Issuer: k.Issuer, Audience: k.Audience}
	}
	return asyncsettle.Rules{Keys: keys, JournalRegion: r.JournalRegion, Epoch: r.Epoch, Decide: r.Decide}
}

// buildSettlePolicy builds and validates an EdgePolicy holding rules and
// optional answer and admission workspace controls.
func buildSettlePolicy(t *testing.T, now int64, rules settleVectorRules,
	mutate func(*routingsnapshot.EdgePolicy)) *routingsnapshot.EdgePolicy {
	t.Helper()
	keys := make([]routingsnapshot.EdgeSettleKey, len(rules.Keys))
	for i, k := range rules.Keys {
		keys[i] = routingsnapshot.EdgeSettleKey{Aud: k.Audience, Iss: k.Issuer, Kid: k.Kid, PublicKey: k.PublicKey}
	}
	slices.SortFunc(keys, func(a, b routingsnapshot.EdgeSettleKey) int { return strings.Compare(a.Kid, b.Kid) })
	var decideRoute *bool
	if rules.Decide {
		tr := true
		decideRoute = &tr
	}
	p := routingsnapshot.EdgePolicy{
		V:                                 1,
		Kind:                              routingsnapshot.PolicyKind,
		Plane:                             routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		IssuedAt:                          now - 5,
		RefreshAt:                         now - 5 + routingsnapshot.PolicyRefreshSeconds,
		NotAfter:                          now - 5 + routingsnapshot.PolicyLifetimeSeconds,
		AcceptedImageDigests:              []string{},
		StageD:                            routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
		FastpathPilotWorkspaces:           []string{},
		FastpathPilotRegions:              []string{"us-central1"},
		GatewayAuthorizeMaxInFlightPerKey: 10,
		AsyncSettleShadowWorkspaces:       []string{},
		ConfiguredRegions:                 []string{"us-central1"},
		PrimaryRegion:                     "us-central1",
		InternalModels:                    []string{},
		AsyncSettle: &routingsnapshot.AsyncSettle{
			AdmissionEnabled: true,
			TicketAuthority:  true,
			TypedRecords:     true,
		},
		FastpathEdgeSettles: &routingsnapshot.EdgeSettles{
			DecideRoute:   decideRoute,
			Epoch:         rules.Epoch,
			JournalRegion: rules.JournalRegion,
			Keys:          keys,
		},
	}
	if mutate != nil {
		mutate(&p)
	}
	raw, err := json.Marshal(p)
	if err != nil {
		t.Fatal(err)
	}
	tree, err := pyjson.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	canon, err := pyjson.Canonical(tree)
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := routingsnapshot.ParseEdgePolicy(canon)
	if err != nil {
		t.Fatalf("ParseEdgePolicy: %v\nbody=%s", err, canon)
	}
	return parsed
}

// buildSettleSnapshot builds and validates a v3 Snapshot holding one endpoint
// and provider display name, or none when endpointID is empty or live holds no
// endpoint. When live is set, the endpoint comes directly from live.Endpoint
// with nothing derived in Go.
func buildSettleSnapshot(t *testing.T, now int64, endpointID, modelID, providerSlug, providerName string,
	live *settleVectorLiveEndpoint) *routingsnapshot.Snapshot {
	t.Helper()
	compiledAt := now - 60
	var liveEndpoint *routingsnapshot.Endpoint
	if live != nil {
		switch live.State {
		case "retired":
			if live.Endpoint != nil {
				t.Fatalf("retired live_endpoint must carry no endpoint: %+v", live)
			}
			endpointID = ""
		case "unchanged", "repriced":
			if live.Endpoint == nil {
				if live.State == "repriced" {
					t.Fatalf("repriced live_endpoint missing endpoint")
				}
				endpointID = ""
			} else {
				if len(live.Endpoint.Epochs) == 0 {
					t.Fatalf("%s live_endpoint missing epochs: %+v", live.State, live.Endpoint)
				}
				liveEndpoint = live.Endpoint
				endpointID = live.Endpoint.ID
				modelID = live.Endpoint.ModelID
				providerSlug = live.Endpoint.Provider
				compiledAt = live.Endpoint.Epochs[0].StartsAt
			}
		default:
			t.Fatalf("unknown live_endpoint state %q", live.State)
		}
	}
	notAfter := compiledAt + 3600
	var providers []routingsnapshot.Provider
	var models []routingsnapshot.Model
	var endpoints []routingsnapshot.Endpoint
	if endpointID != "" {
		providers = []routingsnapshot.Provider{{
			Slug:             providerSlug,
			Name:             providerName,
			BYOKStorageSlugs: []string{},
		}}
		models = []routingsnapshot.Model{{
			ID:           modelID,
			Provider:     providerSlug,
			SupportsChat: true,
		}}
		if liveEndpoint != nil {
			endpoints = []routingsnapshot.Endpoint{*liveEndpoint}
		} else {
			bv := true
			endpoints = []routingsnapshot.Endpoint{{
				ID:                  endpointID,
				ModelID:             modelID,
				Provider:            providerSlug,
				UsageType:           "Credits",
				UpstreamModel:       modelID,
				SupportedParameters: []string{},
				InputModalities:     []string{"text"},
				Privacy:             routingsnapshot.Privacy{Meets: []int64{}},
				GatewayRegions:      routingsnapshot.GatewayRegions{Deny: []string{}},
				Epochs: []routingsnapshot.Epoch{{
					StartsAt:     compiledAt,
					BillingValid: &bv,
					Price: routingsnapshot.Price{
						EndpointID:          endpointID,
						PriceHistoryVersion: 1,
						Tiers:               []routingsnapshot.Tier{},
						Rounding:            "half_up_per_million",
					},
				}},
				Response: routingsnapshot.EndpointResponse{
					InferenceLocation: routingsnapshot.InferenceLocation{
						AdvertisedRegions:         []string{},
						ProviderDeclaredLocations: []string{},
					},
				},
			}}
		}
	} else {
		providers = []routingsnapshot.Provider{}
		models = []routingsnapshot.Model{}
		endpoints = []routingsnapshot.Endpoint{}
	}
	snap := routingsnapshot.Snapshot{
		V:              3,
		Kind:           "tr-routing-snapshot",
		CompiledAt:     compiledAt,
		NotAfter:       notAfter,
		EpochSeconds:   3600,
		SourceRevision: "test-rev",
		Plane:          routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		Settings: routingsnapshot.Settings{
			Regions:       []string{"us-central1"},
			PrimaryRegion: "us-central1",
			RegionPayload: []routingsnapshot.RegionEntry{{
				ID:         "us-central1",
				Name:       "us-central1",
				Primary:    true,
				Enabled:    true,
				APIBaseURL: "https://api.example.com",
			}},
			StageD:                 routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
			RequestRecordWriteMode: "typed",
		},
		Providers: providers,
		Models:    models,
		Endpoints: endpoints,
		Aliases: routingsnapshot.Aliases{
			RouterPrefixRewrites: []routingsnapshot.PrefixRewrite{},
			RouterBaseRewrites:   map[string]string{},
			AliasTargets:         map[string]string{},
			DatedSuffixPattern:   `-\d{4}-\d{2}-\d{2}$`,
			VariantSuffixes:      []routingsnapshot.VariantSuffix{},
			ProviderAliases:      map[string]string{},
			ProviderGroupAliases: map[string][]string{},
			RouterProviderSlugs:  []string{},
			PrivacyTiers:         map[string]int64{},
		},
		Parameters: routingsnapshot.Parameters{
			CapabilityRequired: map[string][]string{},
			Aliases:            map[string][]string{},
			RouteDeclared:      [][]string{},
		},
		RequestedModels: []routingsnapshot.RequestedModel{},
		DecisionChains:  map[string][]string{},
		Ranking: routingsnapshot.Ranking{
			Default:                 map[string]int64{},
			Latency:                 map[string]int64{},
			Throughput:              map[string]int64{},
			PrepaidMinRank:          map[string]int64{},
			ModelProviderPreference: map[string]map[string]int64{},
			ModelWorkload: routingsnapshot.ModelWorkloadRanking{
				Version:   1,
				Workloads: map[string]map[string]map[string]int64{},
			},
		},
		Fees: routingsnapshot.Fees{
			ReceiptRounding: "ceil_ratio",
			TokenRounding:   "half_up_per_million",
		},
	}
	raw, err := json.Marshal(snap)
	if err != nil {
		t.Fatal(err)
	}
	// EnsureASCII keeps non-ASCII provider names printable ASCII for wireCheck.
	tree, err := pyjson.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	asciiRaw, err := pyjson.Dumps(tree, pyjson.Options{SortKeys: false, EnsureASCII: true})
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := routingsnapshot.Parse(asciiRaw)
	if err != nil {
		t.Fatalf("routingsnapshot.Parse: %v", err)
	}
	return parsed
}

type fakeSettleRows struct {
	mu    sync.Mutex
	by    map[string]store.SettleRow
	hook  func(ctx context.Context, id string) (store.SettleRow, bool, error)
	calls atomic.Int64
}

func (f *fakeSettleRows) ReadSettleRow(ctx context.Context, id string) (store.SettleRow, bool, error) {
	f.calls.Add(1)
	f.mu.Lock()
	hook := f.hook
	row, ok := f.by[id]
	f.mu.Unlock()
	if hook != nil {
		return hook(ctx, id)
	}
	return row, ok, nil
}

type fakeSettleRecords struct {
	mu          sync.Mutex
	staged      map[string]store.StagedRecord // key: auth + ":" + hex(digest)
	records     map[string]store.LeaseRecord
	stagedHook  func(ctx context.Context, auth string, digest []byte) (store.StagedRecord, bool, error)
	recordsHook func(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error)
	stagedCalls atomic.Int64
	recordCalls atomic.Int64
}

func (f *fakeSettleRecords) putStaged(auth string, digest, body []byte) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.staged == nil {
		f.staged = map[string]store.StagedRecord{}
	}
	f.staged[auth+":"+hex.EncodeToString(digest)] = store.StagedRecord{
		AuthorizationID: auth,
		Digest:          slices.Clone(digest),
		Body:            slices.Clone(body),
	}
}

func (f *fakeSettleRecords) putRecord(auth string, digest, body []byte) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.records == nil {
		f.records = map[string]store.LeaseRecord{}
	}
	f.records[auth] = store.LeaseRecord{
		AuthorizationID: auth,
		Kind:            "generation",
		WinnerDigest:    slices.Clone(digest),
		Body:            slices.Clone(body),
	}
}

func (f *fakeSettleRecords) ReadStaged(ctx context.Context, auth string, digest []byte) (store.StagedRecord, bool, error) {
	f.stagedCalls.Add(1)
	f.mu.Lock()
	hook := f.stagedHook
	rec, ok := f.staged[auth+":"+hex.EncodeToString(digest)]
	f.mu.Unlock()
	if hook != nil {
		return hook(ctx, auth, digest)
	}
	return rec, ok, nil
}

func (f *fakeSettleRecords) ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error) {
	f.recordCalls.Add(1)
	f.mu.Lock()
	hook := f.recordsHook
	var out map[string]store.LeaseRecord
	if hook == nil {
		out = map[string]store.LeaseRecord{}
		for _, id := range authIDs {
			if rec, ok := f.records[id]; ok {
				out[id] = rec
			}
		}
	}
	f.mu.Unlock()
	if hook != nil {
		return hook(ctx, authIDs)
	}
	return out, nil
}

type fakeSettleAdmitter struct {
	mu           sync.Mutex
	settleFn     func(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string)
	dispFn       func(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer
	settled      []frontdoor.SettleOf
	dispositions []frontdoor.DispositionOf
}

func (f *fakeSettleAdmitter) Authorize(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
	return frontdoor.Authorized{Status: frontdoor.Busy}
}

func (f *fakeSettleAdmitter) Refund(context.Context, frontdoor.RefundOf) frontdoor.TerminalAnswer {
	return frontdoor.TerminalAnswer{Status: frontdoor.Won}
}

func (f *fakeSettleAdmitter) Heartbeat(context.Context, frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
	return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
}

func (f *fakeSettleAdmitter) Enabled(string) bool { return true }

func (f *fakeSettleAdmitter) SettleByOwner(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
	f.mu.Lock()
	f.settled = append(f.settled, s)
	fn := f.settleFn
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, s)
	}
	return frontdoor.TerminalAnswer{Status: frontdoor.Failed}, ""
}

func (f *fakeSettleAdmitter) Disposition(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
	f.mu.Lock()
	f.dispositions = append(f.dispositions, d)
	fn := f.dispFn
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, d)
	}
	return frontdoor.DispositionAnswer{Status: frontdoor.Pending}
}

func (f *fakeSettleAdmitter) counts() (settles, dispositions int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.settled), len(f.dispositions)
}

type settleHarness struct {
	edge       *Edge
	server     *httptest.Server
	client     *http.Client
	upstream   *httptest.Server
	rows       *fakeSettleRows
	records    *fakeSettleRecords
	admitter   *fakeSettleAdmitter
	holder     *LateAdmitter
	logs       *logLines
	clock      *clock
	pyMu       sync.Mutex
	pyFn       func(w http.ResponseWriter, r *http.Request)
	pyStreamFn func(w http.ResponseWriter, r *http.Request)
	pySeen     []seen
	// ends is each settle's ends, by its number as it arrived.
	ends     map[int64][]map[string]string
	boots    *boots
	bootPriv ed25519.PrivateKey
}

func newSettleHarness(t *testing.T, c settleVectorCase, cfgMut func(*Config),
	polMut func(*routingsnapshot.EdgePolicy), snap *routingsnapshot.Snapshot) *settleHarness {
	t.Helper()
	h := &settleHarness{
		rows:     &fakeSettleRows{by: map[string]store.SettleRow{c.Row.AuthorizationID: c.Row.toSettleRow(t)}},
		records:  &fakeSettleRecords{},
		admitter: &fakeSettleAdmitter{},
		holder:   &LateAdmitter{},
		logs:     &logLines{},
		clock:    &clock{},
	}
	h.clock.setUnix(c.Now)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	h.bootPriv = priv
	h.boots = &boots{by: map[string]Boot{"boot-1": {Kid: "boot-1", PublicKey: pub, Verified: true}}}
	h.pyFn = func(w http.ResponseWriter, r *http.Request) {
		if c.Expect.Ask != nil {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(c.Expect.Ask.Won))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(c.Expect.Refusal.StatusCode)
		if c.Expect.Refusal.Body != "" {
			_, _ = w.Write([]byte(c.Expect.Refusal.Body))
			return
		}
		_, _ = w.Write([]byte(defaultRefusalBody))
	}
	upSrv, upPipe := newPipeServer(10101, false, nil, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/internal/fastpath/") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		h.pyMu.Lock()
		streamFn := h.pyStreamFn
		h.pyMu.Unlock()
		if streamFn != nil {
			streamFn(w, r)
			return
		}
		body, _ := io.ReadAll(r.Body)
		h.pyMu.Lock()
		h.pySeen = append(h.pySeen, seen{
			method:  r.Method,
			path:    r.URL.Path,
			query:   r.URL.RawQuery,
			verdict: r.Header.Get(VerdictHeader),
			host:    r.Host,
			body:    string(body),
			headers: r.Header.Clone(),
		})
		fn := h.pyFn
		h.pyMu.Unlock()
		fn(w, r)
	}))
	h.upstream = upSrv
	tr := &http.Transport{DisableCompression: true, DialContext: upPipe.dial}
	t.Cleanup(upSrv.Close)
	t.Cleanup(tr.CloseIdleConnections)

	upstream, _ := url.Parse(upSrv.URL)
	snapURL, _ := url.Parse(upSrv.URL + "/internal/fastpath/routing-snapshot")
	polURL, _ := url.Parse(upSrv.URL + "/internal/fastpath/edge-policy")
	snapPub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	keys := []SnapshotKey{{Kid: "routing-snapshot-1", PublicKey: snapPub}}

	cfg := Config{
		Token:     token,
		Upstream:  upstream,
		Boots:     h.boots,
		Clock:     h.clock.now,
		Logf:      h.logs.logf,
		Transport: tr,
		Snapshot:  SnapshotConfig{URL: snapURL, Keys: keys, Plane: "gcp/us-central1"},
		Policy:    PolicyConfig{URL: polURL, Keys: keys, Plane: "gcp/us-central1"},
		Admitter:  h.holder,
		Settles:   &SettleConfig{Rows: h.rows, Records: h.records},
	}
	if cfgMut != nil {
		cfgMut(&cfg)
	}
	e, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if snap == nil {
		var epID, modelID, provider string
		if c.Settle != nil {
			epID, modelID, provider = c.Settle.Endpoint, c.Settle.Model, c.Settle.Provider
		}
		snap = buildSettleSnapshot(t, c.Now, epID, modelID, provider, c.ProviderName, c.LiveEndpoint)
	}
	pol := buildSettlePolicy(t, c.Now, c.Rules, func(p *routingsnapshot.EdgePolicy) {
		if c.Policy != nil {
			p.AsyncSettle.AdmissionEnabled = c.Policy.AdmissionEnabled
			if !c.Policy.AdmissionEnabled {
				p.FastpathEdgeSettles = nil
			} else {
				if len(c.Policy.AdmissionWorkspaces) > 0 {
					ws := slices.Clone(c.Policy.AdmissionWorkspaces)
					p.AsyncSettle.AdmissionWorkspaces = &ws
				}
				if len(c.Policy.AdmissionExcludedWorkspaces) > 0 {
					ex := slices.Clone(c.Policy.AdmissionExcludedWorkspaces)
					p.AsyncSettle.AdmissionExcludedWorkspaces = &ex
				}
			}
		}
		if polMut != nil {
			polMut(p)
		}
	})
	e.poller.current.Store(hold(snap, routingsnapshot.Claims{
		CompiledAt: snap.CompiledAt, NotAfter: snap.NotAfter, SHA256: "test-snapshot",
	}))
	e.policy.current.Store(&heldPolicy{
		policy: pol,
		claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "test-policy"},
	})
	if c.Expect.Ask != nil {
		digest, err := hex.DecodeString(c.Expect.Ask.FullSHA256)
		if err != nil {
			t.Fatal(err)
		}
		h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status:    frontdoor.Settled,
				Outcome:   "settled",
				Cost:      c.Expect.Ask.Charge,
				CostKnown: true,
				Digest:    digest,
			}
		}
		h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
			return frontdoor.TerminalAnswer{
				Status: frontdoor.Won,
				Kind:   record.Settle,
				Charge: c.Expect.Ask.Charge,
				Digest: digest,
			}, ""
		}
	}
	h.holder.Bind(h.admitter)
	h.edge = e
	h.ends = map[int64][]map[string]string{}
	if e.settles != nil {
		e.settles.ended = func(number int64, authID, end string) {
			h.pyMu.Lock()
			h.ends[number] = append(h.ends[number], map[string]string{"authorization_id": authID, "end": end})
			h.pyMu.Unlock()
		}
	}
	edgeSrv, edgePipe := newPipeServer(10102, false, nil, e)
	h.server = edgeSrv
	h.client = &http.Client{Transport: &http.Transport{DisableCompression: true, DialContext: edgePipe.dial}}
	t.Cleanup(e.FlushPasses)
	t.Cleanup(edgeSrv.Close)
	t.Cleanup(h.client.CloseIdleConnections)
	return h
}

func (h *settleHarness) setPython(fn func(w http.ResponseWriter, r *http.Request)) {
	h.pyMu.Lock()
	h.pyFn = fn
	h.pyStreamFn = nil
	h.pyMu.Unlock()
}

func (h *settleHarness) setPythonStream(fn func(w http.ResponseWriter, r *http.Request)) {
	h.pyMu.Lock()
	h.pyStreamFn = fn
	h.pyMu.Unlock()
}

func (h *settleHarness) pyRequests() []seen {
	h.pyMu.Lock()
	defer h.pyMu.Unlock()
	return slices.Clone(h.pySeen)
}

type postResult struct {
	resp *http.Response
	body []byte
	err  error
}

func (h *settleHarness) doRequest(req *http.Request) postResult {
	resp, err := h.client.Do(req)
	if err != nil {
		return postResult{err: err}
	}
	raw, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		return postResult{resp: resp, err: err}
	}
	return postResult{resp: resp, body: raw}
}

// awaitSignal waits for signal, unless the request that should reach it ends
// first: then the test fails with that request's result, rather than waiting on
// a signal that nothing will send.
func awaitSignal(t *testing.T, signal <-chan struct{}, done <-chan postResult, what string) {
	t.Helper()
	select {
	case <-signal:
	case res := <-done:
		status := 0
		if res.resp != nil {
			status = res.resp.StatusCode
		}
		t.Fatalf("the request ended before %s: err=%v status=%d body=%q", what, res.err, status, res.body)
	}
}

// Headers removed by net/http/httputil.ReverseProxy in Rewrite mode before
// edge.go's Rewrite hook runs (reverseproxy.go: hop-by-hop and forwarding strip).
var (
	edgeRemovedForwardingHeaders = []string{
		"Forwarded",
		"X-Forwarded-For",
		"X-Forwarded-Host",
		"X-Forwarded-Proto",
	}
	edgeRemovedHopByHopHeaders = []string{
		"Connection",
		"Keep-Alive",
		"Proxy-Authenticate",
		"Proxy-Authorization",
		"Proxy-Connection",
		"Te",
		"Trailer",
		"Transfer-Encoding",
		"Upgrade",
	}
)

func settlePostHeaders(headers map[string]string) http.Header {
	h := make(http.Header)
	h.Set(TokenHeader, token)
	h.Set("Content-Type", "application/json")
	h.Set(settlementModeHeader, "async-v1")
	for k, v := range headers {
		if v == "" {
			h.Del(k)
		} else {
			h.Set(k, v)
		}
	}
	return h
}

// assertHandoff compares one request observed at the fake Python upstream
// against what the caller sent: method, path, query, body, Host, the exact
// X-TR-Settlement-Mode header (including its absence), and every other header
// subject only to the named headers that edge.go and httputil.ReverseProxy add,
// remove, or replace on this path.
func (h *settleHarness) assertHandoff(
	t *testing.T,
	got seen,
	method, path, query, body string,
	sentHeaders http.Header,
	wantVerdict Verdict,
) {
	t.Helper()
	if got.method != method {
		t.Fatalf("handoff method = %q, want %q", got.method, method)
	}
	if got.path != path {
		t.Fatalf("handoff path = %q, want %q", got.path, path)
	}
	if got.query != query {
		t.Fatalf("handoff query = %q, want %q", got.query, query)
	}
	if got.body != body {
		t.Fatalf("handoff body len=%d differs from caller len=%d", len(got.body), len(body))
	}
	upURL, err := url.Parse(h.upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	if got.host != upURL.Host {
		t.Fatalf("handoff Host = %q, want upstream %q", got.host, upURL.Host)
	}

	want := sentHeaders.Clone()
	if want == nil {
		want = make(http.Header)
	}
	// Go's http.Client adds User-Agent when omitted; the edge forwards it as is.
	if _, hasUA := want["User-Agent"]; !hasUA {
		want.Set("User-Agent", "Go-http-client/1.1")
	}
	// Go's http.Client sends Content-Length for a non-empty fixed-length body.
	if len(body) > 0 && want.Get("Transfer-Encoding") == "" {
		if _, hasCL := want["Content-Length"]; !hasCL {
			want.Set("Content-Length", strconv.Itoa(len(body)))
		}
	}
	// httputil.ReverseProxy removes headers named in Connection and standard
	// hop-by-hop headers (keeping Te: trailers if requested).
	keepTETrailers := false
	for _, v := range want.Values("Te") {
		for _, tok := range strings.Split(v, ",") {
			if asciiEqualFold(textproto.TrimString(tok), "trailers") {
				keepTETrailers = true
			}
		}
	}
	for _, v := range want.Values("Connection") {
		for _, tok := range strings.Split(v, ",") {
			if name := textproto.TrimString(tok); name != "" {
				want.Del(name)
			}
		}
	}
	for _, name := range edgeRemovedHopByHopHeaders {
		want.Del(name)
	}
	if keepTETrailers {
		want.Set("Te", "trailers")
	}
	// httputil.ReverseProxy strips client forwarding headers in Rewrite mode.
	for _, name := range edgeRemovedForwardingHeaders {
		want.Del(name)
	}
	// edge.go Rewrite always removes any caller VerdictHeader and sets it when
	// the edge attached a boot verdict to the request context.
	want.Del(VerdictHeader)
	if wantVerdict != "" {
		want.Set(VerdictHeader, string(wantVerdict))
	}

	modeKey := textproto.CanonicalMIMEHeaderKey(settlementModeHeader)
	gotMode, gotHasMode := got.headers[modeKey]
	wantMode, wantHasMode := want[modeKey]
	if gotHasMode != wantHasMode || !slices.Equal(gotMode, wantMode) {
		t.Fatalf("handoff %s mismatch: got present=%v values=%v; want present=%v values=%v",
			settlementModeHeader, gotHasMode, gotMode, wantHasMode, wantMode)
	}
	verdictKey := textproto.CanonicalMIMEHeaderKey(VerdictHeader)
	gotVerdict, gotHasVerdict := got.headers[verdictKey]
	wantVerdictVals, wantHasVerdict := want[verdictKey]
	if gotHasVerdict != wantHasVerdict || !slices.Equal(gotVerdict, wantVerdictVals) {
		t.Fatalf("handoff %s mismatch: got present=%v values=%v; want present=%v values=%v",
			VerdictHeader, gotHasVerdict, gotVerdict, wantHasVerdict, wantVerdictVals)
	}
	if !maps.EqualFunc(got.headers, want, slices.Equal) {
		t.Fatalf("handoff headers mismatch:\ngot:  %v\nwant: %v", got.headers, want)
	}
}

func (h *settleHarness) tryPost(body string, headers map[string]string) postResult {
	req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, strings.NewReader(body))
	if err != nil {
		return postResult{err: err}
	}
	req.Header = settlePostHeaders(headers)
	return h.doRequest(req)
}

func (h *settleHarness) post(t *testing.T, body string, headers map[string]string) (*http.Response, []byte) {
	t.Helper()
	res := h.tryPost(body, headers)
	if res.err != nil {
		t.Fatal(res.err)
	}
	return res.resp, res.body
}

func (h *settleHarness) waitInflight() {
	if h.edge.settles != nil {
		h.edge.settles.inflight.Wait()
	}
}

func logFields(line string) map[string]string {
	out := map[string]string{}
	for _, f := range strings.Fields(line) {
		if k, v, ok := strings.Cut(f, "="); ok {
			out[k] = v
		}
	}
	return out
}

// linesWith is the lines that begin with prefix, once every line of a settle
// counted apart that was queued so far has been written.
func (h *settleHarness) linesWith(prefix string) []string {
	if h.edge.settles != nil {
		h.edge.settles.waitAparts()
	}
	return h.logs.with(prefix)
}

// assertPairs holds the totals to one end for each settle that arrived, and each
// end counted apart to its numbered line, and returns the ends as they arrived.
func (h *settleHarness) assertPairs(t *testing.T) []map[string]string {
	t.Helper()
	h.pyMu.Lock()
	ends := maps.Clone(h.ends)
	h.pyMu.Unlock()
	s := h.edge.settles
	s.mu.Lock()
	totals := maps.Clone(s.totals)
	s.mu.Unlock()
	want := map[string]int64{}
	if len(ends) > 0 {
		want["arrived"] = int64(len(ends))
	}
	out := make([]map[string]string, 0, len(ends))
	var apart []string
	for number := int64(1); number <= int64(len(ends)); number++ {
		said := ends[number]
		if len(said) != 1 {
			t.Fatalf("settle %d of %d ended %d times: %v", number, len(ends), len(said), ends)
		}
		want[said[0]["end"]]++
		if settleApart(said[0]["end"]) {
			apart = append(apart, said[0]["end"]+" "+said[0]["authorization_id"])
		}
		out = append(out, said[0])
	}
	if !maps.Equal(totals, want) {
		t.Fatalf("totals %v, want %v", totals, want)
	}
	var told []string
	numbers := map[string]int{}
	for _, l := range h.linesWith("fastpath.settle_apart ") {
		f := logFields(l)
		numbers[f["end"]]++
		if len(f) != 4 || f["process"] != s.process || f["number"] != strconv.Itoa(numbers[f["end"]]) {
			t.Fatalf("line %q, want number %d of its word", l, numbers[f["end"]])
		}
		told = append(told, f["end"]+" "+f["authorization_id"])
	}
	slices.Sort(apart)
	slices.Sort(told)
	if !slices.Equal(apart, told) {
		t.Fatalf("told of %v, want %v", told, apart)
	}
	return out
}

// withSealedEnvelope swaps the row's placeholder envelope for a real v1
// frontdoor.Seal envelope carrying leaseAuthID, and returns the updated row,
// sealed envelope, and the new full record bytes and SHA-256 digest.
func withSealedEnvelope(t *testing.T, c settleVectorCase, leaseAuthID string) (store.SettleRow, string, []byte, []byte) {
	t.Helper()
	row := c.Row.toSettleRow(t)
	eol, err := time.Parse(time.RFC3339Nano, c.Expect.Ask.Row.EndOfLife)
	if err != nil {
		t.Fatal(err)
	}
	key := bytes.Repeat([]byte{0x42}, frontdoor.MinKeySize)
	sealed, err := frontdoor.Seal(key, frontdoor.Envelope{
		Auth:      leaseAuthID,
		Workspace: row.WorkspaceID,
		Lease:     row.LeaseID.StringVal,
		Owner:     "owner-test-1",
		Estimate:  row.EstimatedMicrodollars,
		Stream:    true,
		EndOfLife: eol.UTC(),
		Admission: c.Expect.Ask.Row.Admission,
	})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(row.Payload.StringVal, `"ENVELOPE|streams"`) {
		t.Fatalf("row payload missing placeholder envelope")
	}
	row.Payload.StringVal = strings.Replace(row.Payload.StringVal, `"ENVELOPE|streams"`, `"`+sealed+`"`, 1)
	parsed, why := asyncsettle.Read([]byte(c.Body), c.Rules.toAsyncRules(), c.Now)
	if why != asyncsettle.ReasonNone || parsed == nil {
		t.Fatalf("Read: %q", why)
	}
	ask, why := asyncsettle.Compose(parsed, row, c.ProviderName)
	if why != asyncsettle.ReasonNone || ask == nil {
		t.Fatalf("Compose: %q", why)
	}
	sum := sha256.Sum256(ask.Settle.Full)
	return row, sealed, ask.Settle.Full, sum[:]
}

// mintSettleRequest creates a fresh signed async-v1 settle request, row, and
// rules for an arbitrary authorizationID and workspaceID (used for testing
// marks.HeldBack). The request streams.
func mintSettleRequest(t *testing.T, pub ed25519.PublicKey, priv ed25519.PrivateKey, authID, workspaceID string, now int64) settleVectorCase {
	t.Helper()
	return mintSettle(t, pub, priv, authID, workspaceID, now, true)
}

// mintSettle is mintSettleRequest for a request that streams or does not. The
// row of one that does not has the reason that its prices are frozen under.
func mintSettle(t *testing.T, pub ed25519.PublicKey, priv ed25519.PrivateKey, authID, workspaceID string, now int64, streamed bool) settleVectorCase {
	reason := gwauth.StageDOK
	if !streamed {
		reason = gwauth.StageDLeasedNotStreaming
	}
	return mintSettleRoute(t, pub, priv, authID, workspaceID, now, "chat.completions", streamed, reason)
}

func mintSettleRoute(t *testing.T, pub ed25519.PublicKey, priv ed25519.PrivateKey, authID, workspaceID string, now int64, routeType string, streamed bool, stageDReason string) settleVectorCase {
	t.Helper()
	base := settleVectorNamed(t, "chat_stream_minimal")
	kid := "test-mint-kid"
	genID := gwauth.GenerationID(authID)
	resID := "res-" + authID
	nonce := "nonce-" + authID
	idemKey := "idem-" + authID
	endpoint := "fixture-lab/model-v1@fixture-provider/prepaid"
	model := "fixture-lab/model-v1"
	provider := "fixture-provider"
	snapJSON := `{"candidates":[{"endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid","model_id":"fixture-lab/model-v1","output_convention":"includes_reasoning","price_history_version":1,"prompt_convention":"includes_cache","provider":"fixture-provider","rates":{"cache_creation_micro_per_million":1250000,"cached_input_micro_per_million":500000,"input_micro_per_million":1000000,"output_micro_per_million":2000000},"request_fee_micro":0,"rounding":"half_up_per_million","tiers":[],"usage_type":"Credits"}],"charge_cap":null,"kind":"credits_endpoint","minimum_charge":"one_micro_if_positive","tier_basis":"total_prompt","tier_boundary":"inclusive","tier_fallback":"last_tier","v":1}`
	snapObj, err := billingv1.ParseSnapshot([]byte(snapJSON))
	if err != nil {
		t.Fatal(err)
	}
	snapHash, err := billingv1.CanonicalHash(snapObj)
	if err != nil {
		t.Fatal(err)
	}
	claims := struct {
		AsyncEligible    bool   `json:"async_eligible"`
		Aud              string `json:"aud"`
		AuthorizationID  string `json:"authorization_id"`
		BillingAuthority string `json:"billing_authority"`
		Epoch            int64  `json:"epoch"`
		Exp              int64  `json:"exp"`
		GenerationID     string `json:"generation_id"`
		Iat              int64  `json:"iat"`
		InvocationNonce  string `json:"invocation_nonce"`
		Iss              string `json:"iss"`
		JournalRegion    string `json:"journal_region"`
		KeyID            string `json:"key_id"`
		ReservationID    string `json:"reservation_id"`
		RouteType        string `json:"route_type"`
		SettleOrigin     string `json:"settle_origin"`
		SnapshotHash     string `json:"snapshot_hash"`
		SnapshotVersion  int64  `json:"snapshot_version"`
		Streamed         bool   `json:"streamed"`
		WorkspaceID      string `json:"workspace_id"`
	}{
		AsyncEligible:    true,
		Aud:              "router-settlement",
		AuthorizationID:  authID,
		BillingAuthority: "local",
		Epoch:            1,
		Exp:              now + 240,
		GenerationID:     genID,
		Iat:              now - 60,
		InvocationNonce:  nonce,
		Iss:              "router-fixture",
		JournalRegion:    "us-central1",
		KeyID:            "key-vec-1",
		ReservationID:    resID,
		RouteType:        routeType,
		SettleOrigin:     "typed",
		SnapshotHash:     snapHash,
		SnapshotVersion:  1,
		Streamed:         streamed,
		WorkspaceID:      workspaceID,
	}
	hdr := `{"alg":"EdDSA","kid":"` + kid + `","typ":"tr-async-settle-v1"}`
	hdrB64 := base64.RawURLEncoding.EncodeToString([]byte(hdr))
	payB64 := base64.RawURLEncoding.EncodeToString(routingsnapshot.CanonicalJSON(claims))
	sig := ed25519.Sign(priv, []byte(hdrB64+"."+payB64))
	ticket := hdrB64 + "." + payB64 + "." + base64.RawURLEncoding.EncodeToString(sig)

	bodyObj := map[string]any{
		"billing_snapshot":  json.RawMessage(snapJSON),
		"settlement_ticket": ticket,
		"raw_usage": map[string]any{
			"cache_creation_tokens": 0, "cache_read_tokens": 0,
			"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 0,
		},
		"observed": map[string]any{
			"app_markup": 0, "authority": "local", "custom_markup": 0, "custom_model": false,
			"fusion": false, "image_cost": false, "liberty": false, "native_batch": false,
			"partner": false, "polyphemus": false, "private_tier_basis": false, "receipt_fee": 0,
			"request_fee": 0, "route_type": routeType, "search_cost": false, "service_tier": nil,
			"streamed": streamed, "tool_cost": false, "typed": true, "usage_type": "Credits",
			"user_model": false, "video_cost": false,
		},
		"terminal": map[string]any{
			"authorization_id": authID, "billing_authority": "local", "charge_micro": 200, "epoch": 1,
			"generation_id": genID, "invocation_nonce": nonce, "journal_region": "us-central1",
			"key_id": "key-vec-1", "route_type": routeType, "selected_endpoint": endpoint,
			"snapshot_hash": snapHash, "snapshot_version": 1, "streamed": streamed, "terminal_kind": "settle",
			"usage": map[string]any{
				"cache_creation_tokens": 0, "cache_read_tokens": 0, "output_tokens": 50,
				"reasoning_tokens": 0, "total_prompt_tokens": 100, "uncached_input_tokens": 100,
			},
			"v": 1, "workspace_id": workspaceID,
		},
	}
	bodyBytes, err := json.Marshal(bodyObj)
	if err != nil {
		t.Fatal(err)
	}

	rowPayload := *base.Row.Payload
	rowPayload = strings.ReplaceAll(rowPayload, base.Row.AuthorizationID, authID)
	rowPayload = strings.ReplaceAll(rowPayload, base.Row.WorkspaceID, workspaceID)
	if stageDReason != gwauth.StageDOK {
		ok := `"stage_d_reason":"` + gwauth.StageDOK + `"`
		if strings.Count(rowPayload, ok) != 1 {
			t.Fatalf("the base row has no %s", ok)
		}
		rowPayload = strings.Replace(rowPayload, ok, `"stage_d_reason":"`+stageDReason+`"`, 1)
	}
	// Ensure canonical JSON order for open marked row check.
	tree, err := pyjson.Decode([]byte(rowPayload))
	if err != nil {
		t.Fatal(err)
	}
	canonPayload, err := pyjson.Canonical(tree)
	if err != nil {
		t.Fatal(err)
	}
	payloadStr := string(canonPayload)

	out := base
	settleCopy := *base.Settle
	out.Settle = &settleCopy
	out.Name = "minted-" + authID
	out.Body = string(bodyBytes)
	out.Now = now
	out.Rules = settleVectorRules{
		Keys: []settleVectorKey{{
			Kid:       kid,
			PublicKey: base64.RawURLEncoding.EncodeToString(pub),
			Issuer:    "router-fixture",
			Audience:  "router-settlement",
		}},
		JournalRegion: "us-central1",
		Epoch:         1,
		Decide:        true,
	}
	out.Row.AuthorizationID = authID
	out.Row.WorkspaceID = workspaceID
	out.Row.ReservationID = &resID
	out.Row.InvocationNonce = &nonce
	out.Row.Payload = &payloadStr
	out.Settle.AuthorizationID = authID
	out.Settle.GenerationID = genID
	out.Settle.WorkspaceID = workspaceID
	out.Settle.ReservationID = resID
	out.Settle.InvocationNonce = nonce
	out.Settle.Expires = now + 240
	out.Settle.Endpoint = endpoint
	out.Settle.Model = model
	out.Settle.Provider = provider

	parsed, why := asyncsettle.Read(bodyBytes, out.Rules.toAsyncRules(), now)
	if why != asyncsettle.ReasonNone || parsed == nil {
		t.Fatalf("mint Read failed: %q", why)
	}
	ask, why := asyncsettle.Compose(parsed, out.Row.toSettleRow(t), out.ProviderName)
	if why != asyncsettle.ReasonNone || ask == nil {
		t.Fatalf("mint Compose failed: %q (idem=%s)", why, idemKey)
	}
	sum := sha256.Sum256(ask.Settle.Full)
	out.Expect.Ask = &settleVectorAsk{
		Envelope:   ask.Settle.Envelope,
		Charge:     ask.Settle.Charge,
		Full:       string(ask.Settle.Full),
		FullSHA256: hex.EncodeToString(sum[:]),
		Money:      string(ask.Settle.Money),
		Origin:     ask.Settle.Origin,
		Won:        string(ask.Won),
		Row: settleVectorRowOf{
			Admission: ask.Settle.Row.Admission,
			Lease:     ask.Settle.Row.Lease,
			EndOfLife: ask.Settle.Row.EndOfLife.UTC().Format(time.RFC3339Nano),
		},
	}
	return out
}

func TestSettleNewValidation(t *testing.T) {
	upstream, _ := url.Parse("http://python.internal")
	snapURL, _ := url.Parse("http://python.internal/internal/fastpath/routing-snapshot")
	polURL, _ := url.Parse("http://python.internal/internal/fastpath/edge-policy")
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	keys := []SnapshotKey{{Kid: "k1", PublicKey: pub}}
	b := &boots{}
	rows := &fakeSettleRows{}
	recs := &fakeSettleRecords{}
	snapCfg := SnapshotConfig{URL: snapURL, Keys: keys, Plane: "gcp/us-central1"}
	polCfg := PolicyConfig{URL: polURL, Keys: keys, Plane: "gcp/us-central1"}

	bad := []struct {
		name string
		cfg  Config
	}{
		{"no snapshot url", Config{Token: token, Upstream: upstream, Boots: b, Policy: polCfg, Settles: &SettleConfig{Rows: rows, Records: recs}}},
		{"no policy url", Config{Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Settles: &SettleConfig{Rows: rows, Records: recs}}},
		{"no rows", Config{Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Policy: polCfg, Settles: &SettleConfig{Records: recs}}},
		{"no records", Config{Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Policy: polCfg, Settles: &SettleConfig{Rows: rows}}},
		{"negative AtOnce", Config{Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Policy: polCfg, Settles: &SettleConfig{Rows: rows, Records: recs, AtOnce: -1}}},
		{"negative ReadWithin", Config{Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Policy: polCfg, Settles: &SettleConfig{Rows: rows, Records: recs, ReadWithin: -time.Millisecond}}},
	}
	for _, tc := range bad {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := New(tc.cfg); err == nil {
				t.Fatalf("New accepted %s", tc.name)
			}
		})
	}
	e, err := New(Config{
		Token: token, Upstream: upstream, Boots: b, Snapshot: snapCfg, Policy: polCfg,
		Settles: &SettleConfig{Rows: rows, Records: recs},
	})
	if err != nil {
		t.Fatal(err)
	}
	if e.settles.cfg.AtOnce != 256 || e.settles.cfg.ReadWithin != time.Second {
		t.Fatalf("defaults: AtOnce=%d ReadWithin=%v", e.settles.cfg.AtOnce, e.settles.cfg.ReadWithin)
	}
}

// answerModePythonHandoffs names every accepted async case that answering mode
// hands to Python by design, with the handoff kind, expected reason, and why.
var answerModePythonHandoffs = map[string]struct {
	kind         string
	goPassReason string
	why          string
}{
	"boundary:endpoint:retired": {
		kind:         "go_pass",
		goPassReason: "no_provider_name",
		why:          "Snapshot has no entry for the retired endpoint, so Compose returns no_provider_name and answering mode hands the settle to Python.",
	},
	"prompt_parts_includes_u0_r1_c1": {
		kind: "held_back",
		why:  "Authorization id falls in the StepAnswers held-back hundredth (marks.HeldBack), so answering mode hands the settle to Python and compares it.",
	},
}

// answerModeRefusalExceptions names every refused async case that cannot run
// with answering enabled by design, with its refusal stage and why.
var answerModeRefusalExceptions = map[string]struct {
	stage string
	why   string
}{
	"counted_refused:admission:disabled": {
		stage: "policy_disabled",
		why:   "EdgePolicy forbids fastpath_edge_settles when async_settle.admission_enabled is false, so no answering-mode policy exists.",
	},
	"counted_refused:precedence:disabled_over_stale_epoch": {
		stage: "policy_disabled",
		why:   "EdgePolicy forbids fastpath_edge_settles when async_settle.admission_enabled is false, so no answering-mode policy exists.",
	},
}

// noIntentRefusalStages lists every Python refusal stage that stops before
// intent() returns a SettleOutboxRow. Vectors at these stages carry no settle
// field and Go's Read is not compared on Settle.
var noIntentRefusalStages = map[string]bool{
	"parse":      true,
	"verify":     true,
	"exclusion":  true,
	"decide_off": true,
	"price":      true,
	"intent":     true,
}

// readRefusalWithIntentStages lists the Python refusal stages that run after
// price() and intent() (so the vector carries settle), while Go's Read refuses
// before returning a Settle.
var readRefusalWithIntentStages = map[string]bool{
	"ticket_expired": true,
	"verify_ticket":  true,
}

func TestSettleVectors(t *testing.T) {
	cases := settleVectors(t)
	var totalAsks, totalRefusals int
	var asks, refusals, syncs, goPasses int
	seenHandoffs := map[string]bool{}
	seenRefusalExceptions := map[string]bool{}
	asyncCallerHeaders := map[string]string{"X-Caller-Trace": "corpus-trace"}
	syncCallerHeaders := map[string]string{settlementModeHeader: "sync", "X-Caller-Trace": "corpus-trace"}
	for _, c := range cases {
		if c.Expect.Ask != nil {
			totalAsks++
		} else if c.Expect.Refusal != nil {
			totalRefusals++
		}
		t.Run(c.Name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newSettleHarness(t, c, nil, nil, nil)
				if c.LiveEndpoint != nil {
					snap := h.edge.heldSnapshot().snapshot
					if c.LiveEndpoint.Endpoint == nil {
						if len(snap.Endpoints) != 0 {
							t.Fatalf("snapshot has %d endpoints for %s live_endpoint, want 0", len(snap.Endpoints), c.LiveEndpoint.State)
						}
						if c.Settle != nil && c.Settle.Endpoint != "" {
							if _, ok := snap.Endpoint(c.Settle.Endpoint); ok {
								t.Fatalf("snapshot unexpectedly holds endpoint %q for %s live_endpoint", c.Settle.Endpoint, c.LiveEndpoint.State)
							}
						}
					} else {
						wantEp := *c.LiveEndpoint.Endpoint
						if len(snap.Endpoints) != 1 {
							t.Fatalf("snapshot has %d endpoints, want 1", len(snap.Endpoints))
						}
						if !reflect.DeepEqual(snap.Endpoints[0], wantEp) {
							t.Fatalf("snapshot endpoint mismatch:\ngot:  %+v\nwant: %+v", snap.Endpoints[0], wantEp)
						}
						ep, ok := snap.Endpoint(wantEp.ID)
						if !ok {
							t.Fatalf("snapshot missing live endpoint %q", wantEp.ID)
						}
						if ep.ID != wantEp.ID || ep.ModelID != wantEp.ModelID || ep.Provider != wantEp.Provider {
							t.Fatalf("snapshot endpoint identity mismatch: got (%q,%q,%q) want (%q,%q,%q)",
								ep.ID, ep.ModelID, ep.Provider, wantEp.ID, wantEp.ModelID, wantEp.Provider)
						}
						if ep.UpstreamModel != wantEp.UpstreamModel {
							t.Fatalf("snapshot upstream_model mismatch: got %q want %q", ep.UpstreamModel, wantEp.UpstreamModel)
						}
						if ep.ProviderName != c.ProviderName {
							t.Fatalf("snapshot provider name mismatch: got %q want %q", ep.ProviderName, c.ProviderName)
						}
					}
				}
				if c.Mode == "sync" {
					syncs++
					wantStatus := http.StatusOK
					wantBody := ""
					if c.Expect.Ask != nil {
						if c.Settle == nil {
							t.Fatalf("accepted sync vector missing settle")
						}
						wantBody = c.Expect.Ask.Won
					} else {
						if noIntentRefusalStages[c.Expect.Refusal.Stage] {
							if c.Settle != nil {
								t.Fatalf("sync stage %q must carry no settle, got %+v", c.Expect.Refusal.Stage, c.Settle)
							}
						} else if c.Settle == nil {
							t.Fatalf("sync stage %q must carry settle", c.Expect.Refusal.Stage)
						}
						wantStatus = c.Expect.Refusal.StatusCode
						wantBody = c.Expect.Refusal.Body
					}
					resp, body := h.post(t, c.Body, syncCallerHeaders)
					h.waitInflight()
					if resp.StatusCode != wantStatus || string(body) != wantBody {
						t.Fatalf("sync response: status=%d want=%d body=%q want=%q",
							resp.StatusCode, wantStatus, body, wantBody)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("sync python saw %d requests, want 1", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(syncCallerHeaders), Absent)
					if sCount, dCount := h.admitter.counts(); sCount != 0 || dCount != 0 {
						t.Fatalf("sync settle called front door: settles=%d dispositions=%d", sCount, dCount)
					}
					if reads := h.rows.calls.Load(); reads != 0 {
						t.Fatalf("sync settle read row store %d times", reads)
					}
					if ended := h.assertPairs(t); len(ended) != 0 {
						t.Fatalf("sync settle recorded async ends: %+v", ended)
					}
					h.edge.settles.flush(false)
					lines := parsedLines(t, h.logs)
					if len(lines) != 1 || lines[0].Of != CountsSettles || lines[0].Counts["arrived"] != 0 ||
						lines[0].Counts["answered"] != 0 || len(lines[0].ByName["ends"]) != 0 ||
						lines[0].ByName["wires"]["sync"] != 1 || len(lines[0].ByName["wires"]) != 1 {
						t.Fatalf("sync counts: %+v", lines)
					}
					return
				}

				if c.Expect.GoPassReason != "" {
					goPasses++
					if c.Expect.Ask == nil || c.Settle == nil {
						t.Fatalf("go_pass_reason %q requires Python ask and settle", c.Expect.GoPassReason)
					}
					handoff, listed := answerModePythonHandoffs[c.Name]
					if !listed || handoff.kind != "go_pass" || c.Expect.GoPassReason != handoff.goPassReason {
						t.Fatalf("unexpected go_pass_reason %q for case %q (handoff=%+v)", c.Expect.GoPassReason, c.Name, handoff)
					}
					seenHandoffs[c.Name] = true
					// Comparison mode forwards to Python and counts a gap without asking the front door.
					resp, body := h.post(t, c.Body, asyncCallerHeaders)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != c.Expect.Ask.Won {
						t.Fatalf("compare response: %d %q", resp.StatusCode, body)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("compare python saw %d requests, want 1", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
					if sCount, dCount := h.admitter.counts(); sCount != 0 || dCount != 0 {
						t.Fatalf("compare go-pass called front door: settles=%d dispositions=%d", sCount, dCount)
					}
					ended := h.assertPairs(t)
					wantCompareEnd := "gap." + c.Expect.GoPassReason
					if len(ended) != 1 || ended[0]["end"] != wantCompareEnd ||
						ended[0]["authorization_id"] != c.Settle.AuthorizationID {
						t.Fatalf("compare ended: %+v, want %q", ended, wantCompareEnd)
					}

					// Answering mode hands a stream's settle on to Python with passed.<reason> and asks
					// nobody. One that does not stream is compared there too.
					hAns := newSettleHarness(t, c, nil, func(p *routingsnapshot.EdgePolicy) {
						ws := []string{c.Settle.WorkspaceID}
						p.FastpathEdgeSettles.AnswerWorkspaces = &ws
					}, nil)
					respAns, bodyAns := hAns.post(t, c.Body, asyncCallerHeaders)
					hAns.waitInflight()
					if respAns.StatusCode != http.StatusOK || string(bodyAns) != c.Expect.Ask.Won {
						t.Fatalf("answer response: %d %q", respAns.StatusCode, bodyAns)
					}
					reqsAns := hAns.pyRequests()
					if len(reqsAns) != 1 {
						t.Fatalf("answer python saw %d requests, want 1", len(reqsAns))
					}
					hAns.assertHandoff(t, reqsAns[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
					if sCount, dCount := hAns.admitter.counts(); sCount != 0 || dCount != 0 {
						t.Fatalf("answer go-pass called front door: settles=%d dispositions=%d", sCount, dCount)
					}
					endedAns := hAns.assertPairs(t)
					wantPassEnd := wantCompareEnd
					if c.Settle.Streamed {
						wantPassEnd = "passed." + c.Expect.GoPassReason
					}
					if len(endedAns) != 1 || endedAns[0]["end"] != wantPassEnd ||
						endedAns[0]["authorization_id"] != c.Settle.AuthorizationID {
						t.Fatalf("answer ended: %+v, want %q", endedAns, wantPassEnd)
					}
					return
				}

				if c.Expect.Ask != nil {
					asks++
					if c.Settle == nil {
						t.Fatalf("accepted vector missing settle")
					}
					var gotDisp frontdoor.DispositionOf
					orig := h.admitter.dispFn
					h.admitter.dispFn = func(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
						gotDisp = d
						return orig(ctx, d)
					}
					resp, body := h.post(t, c.Body, asyncCallerHeaders)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != c.Expect.Ask.Won {
						t.Fatalf("response: %d %q", resp.StatusCode, body)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("compare python saw %d requests, want 1", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
					ended := h.assertPairs(t)
					if len(ended) != 1 || ended[0]["end"] != "same" ||
						ended[0]["authorization_id"] != c.Settle.AuthorizationID {
						t.Fatalf("ended: %+v", ended)
					}
					if !gotDisp.Decided || gotDisp.Envelope != c.Expect.Ask.Envelope ||
						gotDisp.Row == nil || gotDisp.Row.Admission != c.Expect.Ask.Row.Admission ||
						gotDisp.Row.Lease != c.Expect.Ask.Row.Lease {
						t.Fatalf("disposition ask: %+v", gotDisp)
					}
					if diffs := h.linesWith(settleDiffPrefix); len(diffs) != 0 {
						t.Fatalf("unexpected differs: %v", diffs)
					}
					h.edge.settles.flush(false)
					lines := parsedLines(t, h.logs)
					if len(lines) != 1 || lines[0].Of != CountsSettles || lines[0].Counts["arrived"] != 1 ||
						lines[0].Counts["answered"] != 0 || lines[0].ByName["ends"]["same"] != 1 ||
						lines[0].ByName["wires"]["async_v1"] != 1 {
						t.Fatalf("counts: %+v", lines)
					}

					// Answering mode: enable AnswerWorkspaces for this case's workspace and
					// hold SettleByOwner to the vector's recorded ask (with edge origin).
					hAns := newSettleHarness(t, c, nil, func(p *routingsnapshot.EdgePolicy) {
						ws := []string{c.Settle.WorkspaceID}
						p.FastpathEdgeSettles.AnswerWorkspaces = &ws
					}, nil)
					hAns.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
						sum := sha256.Sum256(s.Full)
						return frontdoor.TerminalAnswer{
							Status: frontdoor.Won,
							Kind:   record.Settle,
							Charge: s.Charge,
							Digest: sum[:],
						}, ""
					}
					handoff, listed := answerModePythonHandoffs[c.Name]
					if listed {
						if handoff.kind != "held_back" {
							t.Fatalf("case %q listed for answering-mode handoff kind %q without matching path", c.Name, handoff.kind)
						}
						seenHandoffs[c.Name] = true
						if !c.Settle.Streamed || !marks.HeldBack(c.Settle.AuthorizationID, marks.StepAnswers) {
							t.Fatalf("case %q listed as held_back (%s), but the edge holds none such back", c.Name, handoff.why)
						}
					}
					// The edge answers chat/responses streams alone when the step 15 and 17
					// answering flags are off, so non-streaming and messages settles go the same way.
					if listed || !c.Settle.Streamed || c.Settle.RouteType == "messages" {
						respAns, bodyAns := hAns.post(t, c.Body, asyncCallerHeaders)
						hAns.waitInflight()
						if respAns.StatusCode != http.StatusOK || string(bodyAns) != c.Expect.Ask.Won {
							t.Fatalf("answer held-back response: %d %q", respAns.StatusCode, bodyAns)
						}
						reqsAns := hAns.pyRequests()
						if len(reqsAns) != 1 {
							t.Fatalf("answer held-back python saw %d requests, want 1", len(reqsAns))
						}
						hAns.assertHandoff(t, reqsAns[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
						if sCount, dCount := hAns.admitter.counts(); sCount != 0 || dCount != 1 {
							t.Fatalf("answer held-back front door calls: settles=%d dispositions=%d, want 0 and 1", sCount, dCount)
						}
						endedAns := hAns.assertPairs(t)
						if len(endedAns) != 1 || endedAns[0]["end"] != "same" ||
							endedAns[0]["authorization_id"] != c.Settle.AuthorizationID {
							t.Fatalf("answer held-back ended: %+v", endedAns)
						}
						if diffs := hAns.linesWith(settleDiffPrefix); len(diffs) != 0 {
							t.Fatalf("answer held-back unexpected differs: %v", diffs)
						}
						hAns.edge.settles.flush(false)
						ansLines := parsedLines(t, hAns.logs)
						if len(ansLines) != 1 || ansLines[0].Of != CountsSettles || ansLines[0].Counts["arrived"] != 1 ||
							ansLines[0].Counts["answered"] != 0 || ansLines[0].ByName["ends"]["same"] != 1 ||
							ansLines[0].ByName["wires"]["async_v1"] != 1 {
							t.Fatalf("answer held-back counts: %+v", ansLines)
						}
						totals, wantHeldBack := hAns.linesWith(settlesTotalPrefix), "{}"
						if listed {
							wantHeldBack = `{"same":1}`
						}
						if len(totals) != 1 || logFields(totals[0])["held_back"] != wantHeldBack {
							t.Fatalf("answer held-back totals: %v", totals)
						}
						return
					}
					if marks.HeldBack(c.Settle.AuthorizationID, marks.StepAnswers) {
						t.Fatalf("unlisted case %q is held back by marks.HeldBack(StepAnswers)", c.Name)
					}
					var wantSettle frontdoor.SettleOf
					dec := json.NewDecoder(strings.NewReader(c.Expect.Ask.FrontDoorBody))
					dec.DisallowUnknownFields()
					if err := dec.Decode(&wantSettle); err != nil {
						t.Fatalf("decode frontdoor_body: %v", err)
					}
					if wantSettle.Origin != "async_v1" {
						t.Fatalf("recorded async frontdoor_body origin=%q, want async_v1", wantSettle.Origin)
					}
					wantSettle.Origin = settleOriginEdge

					respAns, bodyAns := hAns.post(t, c.Body, asyncCallerHeaders)
					hAns.waitInflight()
					if respAns.StatusCode != http.StatusOK || string(bodyAns) != c.Expect.Ask.Won {
						t.Fatalf("answer response: status=%d want=%d body=%q want=%q",
							respAns.StatusCode, http.StatusOK, bodyAns, c.Expect.Ask.Won)
					}
					if reqs := hAns.pyRequests(); len(reqs) != 0 {
						t.Fatalf("answer mode called python %d times, want 0", len(reqs))
					}
					hAns.admitter.mu.Lock()
					settledCalls := slices.Clone(hAns.admitter.settled)
					dispCalls := len(hAns.admitter.dispositions)
					hAns.admitter.mu.Unlock()
					if len(settledCalls) != 1 || dispCalls != 0 {
						t.Fatalf("answer front door calls: settles=%d dispositions=%d, want 1 and 0", len(settledCalls), dispCalls)
					}
					if !reflect.DeepEqual(settledCalls[0], wantSettle) {
						got := settledCalls[0]
						t.Fatalf("answer SettleByOwner mismatch: got envelope=%q charge=%d origin=%q endpoint=%q row=%+v fullSame=%v moneySame=%v; want envelope=%q charge=%d origin=%q endpoint=%q row=%+v",
							got.Envelope, got.Charge, got.Origin, got.Endpoint, got.Row,
							bytes.Equal(got.Full, wantSettle.Full), bytes.Equal(got.Money, wantSettle.Money),
							wantSettle.Envelope, wantSettle.Charge, wantSettle.Origin, wantSettle.Endpoint, wantSettle.Row)
					}
					endedAns := hAns.assertPairs(t)
					if len(endedAns) != 1 || endedAns[0]["end"] != "answered" ||
						endedAns[0]["authorization_id"] != c.Settle.AuthorizationID {
						t.Fatalf("answer ended: %+v", endedAns)
					}
					hAns.edge.settles.flush(false)
					ansLines := parsedLines(t, hAns.logs)
					if len(ansLines) != 1 || ansLines[0].Of != CountsSettles || ansLines[0].Counts["arrived"] != 1 ||
						ansLines[0].Counts["answered"] != 1 || ansLines[0].ByName["ends"]["answered"] != 1 ||
						ansLines[0].ByName["wires"]["async_v1"] != 1 {
						t.Fatalf("answer counts: %+v", ansLines)
					}
					return
				}

				refusals++
				stage := c.Expect.Refusal.Stage
				wantReason := c.Expect.Refusal.Reason
				wantBody := c.Expect.Refusal.Body
				if wantBody == "" {
					wantBody = defaultRefusalBody
				}
				if noIntentRefusalStages[stage] {
					if c.Settle != nil {
						t.Fatalf("stage %q refused before intent() and must carry no settle, got %+v", stage, c.Settle)
					}
				} else if c.Settle == nil {
					t.Fatalf("stage %q ran past intent() and must carry settle", stage)
				}

				if stage == "policy_disabled" {
					exc, listed := answerModeRefusalExceptions[c.Name]
					if !listed || exc.stage != stage {
						t.Fatalf("unlisted policy_disabled refusal %q", c.Name)
					}
					seenRefusalExceptions[c.Name] = true
					resp, body := h.post(t, c.Body, asyncCallerHeaders)
					h.waitInflight()
					if resp.StatusCode != c.Expect.Refusal.StatusCode ||
						resp.Header.Get("Content-Type") != "application/json" ||
						string(body) != wantBody {
						t.Fatalf("policy_disabled response: %d %q", resp.StatusCode, body)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("policy_disabled python saw %d requests, want 1", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
					if reads := h.rows.calls.Load(); reads != 0 {
						t.Fatalf("policy_disabled read row store %d times", reads)
					}
					if sCount, dCount := h.admitter.counts(); sCount != 0 || dCount != 0 {
						t.Fatalf("policy_disabled called front door: settles=%d dispositions=%d", sCount, dCount)
					}
					ended := h.assertPairs(t)
					wantEnd := "passed." + wantReason
					if len(ended) != 1 || ended[0]["end"] != wantEnd || ended[0]["authorization_id"] != "-" {
						t.Fatalf("policy_disabled ended: %+v, want %q", ended, wantEnd)
					}
					h.edge.settles.flush(false)
					lines := parsedLines(t, h.logs)
					if len(lines) != 1 || lines[0].ByName["wires"]["async_v1"] != 1 ||
						lines[0].ByName["wires"]["no_rules"] != 1 {
						t.Fatalf("policy_disabled counts: %+v", lines)
					}
					return
				}
				if _, listed := answerModeRefusalExceptions[c.Name]; listed {
					t.Fatalf("case %q listed in answerModeRefusalExceptions with stage %q", c.Name, stage)
				}

				read, readWhy := asyncsettle.Read([]byte(c.Body), c.Rules.toAsyncRules(), c.Now)
				var wantRowReads int64
				wantAuthID := "-"
				switch {
				case noIntentRefusalStages[stage], readRefusalWithIntentStages[stage]:
					if read != nil || string(readWhy) != wantReason {
						t.Fatalf("Read for stage %q got settle!=nil=%v reason=%q, want nil / %q",
							stage, read != nil, readWhy, wantReason)
					}
					wantRowReads = 0
					wantAuthID = "-"
				case stage == "policy_not_taken":
					if readWhy != asyncsettle.ReasonNone || read == nil {
						t.Fatalf("unexpected Read refusal %q for policy_not_taken (%s)", readWhy, c.Name)
					}
					if wantSettle := c.Settle.toAsyncSettle(); *read != wantSettle {
						t.Fatalf("policy_not_taken Read settle mismatch:\ngot:  %+v\nwant: %+v", *read, wantSettle)
					}
					wantRowReads = 0
					wantAuthID = c.Settle.AuthorizationID
				default:
					if readWhy != asyncsettle.ReasonNone || read == nil {
						t.Fatalf("unexpected Read refusal %q for stage %q (%s)", readWhy, stage, c.Name)
					}
					if wantSettle := c.Settle.toAsyncSettle(); *read != wantSettle {
						t.Fatalf("Read settle mismatch for stage %q:\ngot:  %+v\nwant: %+v", stage, *read, wantSettle)
					}
					wantRowReads = 1
					wantAuthID = c.Settle.AuthorizationID
				}

				checkRefusal := func(harness *settleHarness, label string) ([]map[string]string, int) {
					resp, body := harness.post(t, c.Body, asyncCallerHeaders)
					harness.waitInflight()
					if resp.StatusCode != c.Expect.Refusal.StatusCode ||
						resp.Header.Get("Content-Type") != "application/json" ||
						string(body) != wantBody {
						t.Fatalf("%s response: status=%d want=%d ct=%q body=%q want=%q",
							label, resp.StatusCode, c.Expect.Refusal.StatusCode, resp.Header.Get("Content-Type"), body, wantBody)
					}
					reqs := harness.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("%s python saw %d requests, want 1", label, len(reqs))
					}
					harness.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", c.Body, settlePostHeaders(asyncCallerHeaders), Absent)
					if reads := harness.rows.calls.Load(); reads != wantRowReads {
						t.Fatalf("%s read row store %d times, want %d", label, reads, wantRowReads)
					}
					sCount, dCount := harness.admitter.counts()
					if sCount != 0 || dCount != 0 {
						t.Fatalf("%s refused case called front door: settles=%d dispositions=%d", label, sCount, dCount)
					}
					ended := harness.assertPairs(t)
					wantEnd := "passed." + wantReason
					if len(ended) != 1 || ended[0]["end"] != wantEnd || ended[0]["authorization_id"] != wantAuthID {
						t.Fatalf("%s ended: %+v, want end=%q auth=%q", label, ended, wantEnd, wantAuthID)
					}
					harness.edge.settles.flush(false)
					lines := parsedLines(t, harness.logs)
					if len(lines) != 1 || lines[0].Of != CountsSettles || lines[0].Counts["arrived"] != 1 ||
						lines[0].Counts["answered"] != 0 || lines[0].ByName["ends"]["passed"] != 1 ||
						lines[0].ByName["reasons"][wantReason] != 1 || lines[0].ByName["wires"]["async_v1"] != 1 {
						t.Fatalf("%s counts: %+v", label, lines)
					}
					return ended, dCount
				}

				compEnded, compDisps := checkRefusal(h, "compare")

				// Answering mode: enable answering for all workspaces and wire a live
				// SettleByOwner so a bug that skips refusal settles and fails loudly.
				hAns := newSettleHarness(t, c, nil, func(p *routingsnapshot.EdgePolicy) {
					pct := int64(100)
					p.FastpathEdgeSettles.AnswerPercent = &pct
				}, nil)
				hAns.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
					sum := sha256.Sum256(s.Full)
					return frontdoor.TerminalAnswer{
						Status: frontdoor.Won,
						Kind:   record.Settle,
						Charge: s.Charge,
						Digest: sum[:],
					}, ""
				}
				ansEnded, ansDisps := checkRefusal(hAns, "answer")
				if !reflect.DeepEqual(ansEnded, compEnded) {
					t.Fatalf("answer ended %+v differs from compare ended %+v", ansEnded, compEnded)
				}
				if ansDisps != compDisps {
					t.Fatalf("answer dispositions %d differs from compare dispositions %d", ansDisps, compDisps)
				}
			})
		})
	}
	if os.Getenv(settleVectorsEnv) != "" {
		if asks+refusals+syncs+goPasses != len(cases) {
			t.Fatalf("asks=%d refusals=%d syncs=%d goPasses=%d total=%d", asks, refusals, syncs, goPasses, len(cases))
		}
		if len(cases) >= 100 {
			for name, handoff := range answerModePythonHandoffs {
				if handoff.kind == "go_pass" && !seenHandoffs[name] {
					t.Errorf("answerModePythonHandoffs entry %q was not exercised", name)
				}
			}
			for name := range answerModeRefusalExceptions {
				if !seenRefusalExceptions[name] {
					t.Errorf("answerModeRefusalExceptions entry %q was not exercised", name)
				}
			}
		}
	} else {
		if totalAsks == 0 || totalRefusals == 0 {
			t.Fatalf("asks=%d refusals=%d", totalAsks, totalRefusals)
		}
		if asks+refusals+syncs+goPasses == len(cases) {
			for name, handoff := range answerModePythonHandoffs {
				if handoff.kind == "held_back" && !seenHandoffs[name] {
					t.Errorf("answerModePythonHandoffs entry %q was not exercised", name)
				}
			}
		}
	}
}

func TestSettleComparisonEndsAndDiffers(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")

	t.Run("same with gzipped python answer", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			var gz bytes.Buffer
			zw := gzip.NewWriter(&gz)
			_, _ = zw.Write([]byte(base.Expect.Ask.Won))
			_ = zw.Close()
			rawGZ := gz.Bytes()
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Encoding", "gzip")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write(rawGZ)
			})
			resp, got := h.post(t, base.Body, nil)
			h.waitInflight()
			if resp.StatusCode != http.StatusOK || !bytes.Equal(got, rawGZ) {
				t.Fatalf("gzipped bytes changed: %d len=%d", resp.StatusCode, len(got))
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "same" {
				t.Fatalf("ended=%+v", ended)
			}
		})
	})

	t.Run("differs answer paths sorted capped at eight and no values", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			// Ten differing paths, with a sentinel value that must never be logged.
			pyBody := `{"data":{"acceptance":{"status":"duplicate","payload_hash":"SECRET_HASH_VALUE","settlement_status":"failed","z_extra":"SECRET_Z"},"trusted_router_settlement":{"v":9,"settlement_id":"SECRET_SID","settlement_status":"failed","cost_microdollars":999999,"status_url":"SECRET_URL","poll_after_ms":500,"a_extra":"SECRET_A","b_extra":"SECRET_B"}}}`
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "differs" {
				t.Fatalf("ended=%+v", ended)
			}
			diffs := h.linesWith(settleDiffPrefix)
			if len(diffs) != 1 {
				t.Fatalf("diff lines: %v", diffs)
			}
			f := logFields(diffs[0])
			wantMembers := strings.Join([]string{
				"data.acceptance.payload_hash",
				"data.acceptance.settlement_status",
				"data.acceptance.z_extra",
				"data.trusted_router_settlement.a_extra",
				"data.trusted_router_settlement.b_extra",
				"data.trusted_router_settlement.cost_microdollars",
				"data.trusted_router_settlement.poll_after_ms",
				"data.trusted_router_settlement.settlement_id",
			}, ",")
			if f["authorization_id"] != base.Settle.AuthorizationID || f["what"] != "answer" ||
				f["python"] != "200" || f["members"] != wantMembers {
				t.Fatalf("diff fields: %+v\nwant members: %s", f, wantMembers)
			}
			allLogs := h.logs.all()
			for _, secret := range []string{"SECRET_HASH_VALUE", "SECRET_SID", "SECRET_URL", "999999", "SECRET_A"} {
				if strings.Contains(allLogs, secret) {
					t.Fatalf("logged secret value %q in %s", secret, allLogs)
				}
			}
		})
	})

	t.Run("differs answer encoding only logs members=bytes", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(" " + base.Expect.Ask.Won))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			diffs := h.linesWith(settleDiffPrefix)
			if ended[0]["end"] != "differs" || len(diffs) != 1 || logFields(diffs[0])["members"] != "bytes" {
				t.Fatalf("ended=%+v diffs=%v", ended, diffs)
			}
		})
	})

	t.Run("differs winner and charge", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			disp frontdoor.DispositionAnswer
			what string
		}{
			{"winner refunded", frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "refunded", Cost: 0, CostKnown: true}, "winner"},
			{"winner reaped", frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "reaped_snapshot", Cost: base.Expect.Ask.Charge, CostKnown: true}, "winner"},
			{"charge differs", frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "settled", Cost: base.Expect.Ask.Charge + 1, CostKnown: true}, "charge"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, nil, nil)
					h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer { return tc.disp }
					h.post(t, base.Body, nil)
					h.waitInflight()
					ended := h.assertPairs(t)
					diffs := h.linesWith(settleDiffPrefix)
					if ended[0]["end"] != "differs" || len(diffs) != 1 {
						t.Fatalf("ended=%+v diffs=%v", ended, diffs)
					}
					f := logFields(diffs[0])
					if f["what"] != tc.what || f["python"] != "200" || f["members"] != "-" {
						t.Fatalf("diff fields: %+v", f)
					}
				})
			})
		}
	})

	t.Run("differs record immediate staged, lease record fallback, tags privacy, bad envelope", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			row, _, ourFull, _ := withSealedEnvelope(t, base, "lease-auth-1")
			otherFull := strings.Replace(string(ourFull), `\"provider_name\":\"Fixture Provider\"`, `\"provider_name\":\"SECRET PROVIDER\"`, 1)
			otherFull = strings.Replace(otherFull, `\"tags\":{}`, `\"tags\":{\"secret_tag_key\":\"secret_tag_val\"}`, 1)
			otherFull = strings.Replace(otherFull, `"shard":16`, `"shard":3`, 1)
			otherSum := sha256.Sum256([]byte(otherFull))

			// 1. Found immediately in ReadStaged.
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[row.AuthorizationID] = row
			h.records.putStaged("lease-auth-1", otherSum[:], []byte(otherFull))
			h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled",
					Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
				}
			}
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			diffs := h.linesWith(settleDiffPrefix)
			if ended[0]["end"] != "differs" || len(diffs) != 1 {
				t.Fatalf("ended=%+v diffs=%v", ended, diffs)
			}
			f, members := logFields(diffs[0]), h.linesWith(settleMembersPrefix)
			want := "activity.shard,generation.payload.provider_name,generation.payload.tags"
			if f["what"] != "record" || f["python"] != "200" || f["members"] != "-" ||
				len(members) != 1 || logFields(members[0])["members"] != want ||
				logFields(members[0])["authorization_id"] != f["authorization_id"] {
				t.Fatalf("staged record diff: %+v, members %v, want %q", f, members, want)
			}
			if strings.Contains(h.logs.all(), "secret_tag") || strings.Contains(h.logs.all(), "SECRET PROVIDER") {
				t.Fatalf("leaked tag or provider value: %s", h.logs.all())
			}

			// 2. Absent in ReadStaged, found in ReadLeaseRecords.
			h2 := newSettleHarness(t, base, nil, nil, nil)
			h2.rows.by[row.AuthorizationID] = row
			h2.records.putRecord("lease-auth-1", otherSum[:], []byte(otherFull))
			h2.admitter.dispFn = h.admitter.dispFn
			h2.post(t, base.Body, nil)
			h2.waitInflight()
			diffs2 := h2.linesWith(settleMembersPrefix)
			if len(diffs2) != 1 || logFields(diffs2[0])["members"] != want || h2.records.recordCalls.Load() != 1 {
				t.Fatalf("lease record fallback: diffs=%v calls=%d", diffs2, h2.records.recordCalls.Load())
			}

			// 3. Unparseable placeholder envelope gives members=unread without reading store.
			h3 := newSettleHarness(t, base, nil, nil, nil)
			h3.admitter.dispFn = h.admitter.dispFn
			h3.post(t, base.Body, nil)
			h3.waitInflight()
			diffs3 := h3.linesWith(settleMembersPrefix)
			if len(diffs3) != 1 || logFields(diffs3[0])["members"] != "unread" || h3.records.stagedCalls.Load() != 0 {
				t.Fatalf("bad envelope diff: diffs=%v stagedCalls=%d", diffs3, h3.records.stagedCalls.Load())
			}
		})
	})

	t.Run("no_verdict cases", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			disp frontdoor.DispositionAnswer
		}{
			{"pending", frontdoor.DispositionAnswer{Status: frontdoor.Pending}},
			{"failed", frontdoor.DispositionAnswer{Status: frontdoor.Failed}},
			{"invalid", frontdoor.DispositionAnswer{Status: frontdoor.Invalid}},
			{"settled no digest", frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "settled", Cost: base.Expect.Ask.Charge, CostKnown: true}},
			{"settled cost unknown", frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "settled", CostKnown: false, Digest: make([]byte, 32)}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, nil, nil)
					h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer { return tc.disp }
					h.post(t, base.Body, nil)
					h.waitInflight()
					ended := h.assertPairs(t)
					if ended[0]["end"] != "no_verdict" || len(h.linesWith(settleDiffPrefix)) != 0 {
						t.Fatalf("ended=%+v diffs=%v", ended, h.linesWith(settleDiffPrefix))
					}
				})
			})
		}
	})

	t.Run("lost undecided expired and refused", func(t *testing.T) {
		syncBody := func(reason string) string {
			return fmt.Sprintf(`{"data":{"acceptance":{"status":"sync_required","payload_hash":null,"settlement_status":null},"reason":%q}}`, reason)
		}
		for _, tc := range []struct {
			name     string
			status   int
			body     string
			advance  int64
			wantEnd  string
			wantWhat string
		}{
			{"lost 409", http.StatusConflict, competingConflict409, 0, "lost", ""},
			{"undecided admission_stale", http.StatusOK, syncBody("admission_stale"), 0, "undecided", ""},
			{"expired after clock passes exp", http.StatusOK, syncBody("ticket_expired"), base.Settle.Expires - base.Now, "expired", ""},
			{"refused ticket_expired before exp", http.StatusOK, syncBody("ticket_expired"), 0, "differs", "refused"},
			{"refused sync_required disabled", http.StatusOK, syncBody("disabled"), 0, "differs", "refused"},
			{"refused 200 accepted", http.StatusOK, `{"data":{"acceptance":{"status":"accepted"}}}`, 0, "differs", "refused"},
			{"refused 200 malformed json", http.StatusOK, `not-json`, 0, "differs", "refused"},
			{"refused 202 pending", http.StatusAccepted, `{"data":{"acceptance":{"status":"accepted"}}}`, 0, "differs", "refused"},
			{"refused 400", http.StatusBadRequest, `{"error":{"code":400}}`, 0, "differs", "refused"},
			{"refused 401", http.StatusUnauthorized, `{"error":{"code":401}}`, 0, "differs", "refused"},
			{"refused 422", http.StatusUnprocessableEntity, `{"error":{"code":422}}`, 0, "differs", "refused"},
			{"unanswered 500", http.StatusInternalServerError, `{"error":{"code":500}}`, 0, "unanswered", ""},
			{"unanswered 503", http.StatusServiceUnavailable, `{"error":{"code":503}}`, 0, "unanswered", ""},
			{"unanswered 204", http.StatusNoContent, "", 0, "unanswered", ""},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, nil, nil)
					h.setPython(func(w http.ResponseWriter, r *http.Request) {
						if tc.advance > 0 {
							h.clock.setUnix(base.Now + tc.advance)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(tc.status)
						_, _ = w.Write([]byte(tc.body))
					})
					h.post(t, base.Body, nil)
					h.waitInflight()
					ended := h.assertPairs(t)
					if ended[0]["end"] != tc.wantEnd {
						t.Fatalf("ended=%+v, want %q", ended, tc.wantEnd)
					}
					diffs := h.linesWith(settleDiffPrefix)
					if tc.wantWhat == "" {
						if len(diffs) != 0 {
							t.Fatalf("unexpected diffs: %v", diffs)
						}
					} else {
						if len(diffs) != 1 || logFields(diffs[0])["what"] != tc.wantWhat ||
							logFields(diffs[0])["python"] != strconv.Itoa(tc.status) {
							t.Fatalf("diffs=%v want what=%q status=%d", diffs, tc.wantWhat, tc.status)
						}
					}
				})
			})
		}
	})

	t.Run("unanswered longer than 64 KiB and bad encoding", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			big := strings.Repeat("a", maxSettleResponse+1)
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(big))
			})
			resp, got := h.post(t, base.Body, nil)
			h.waitInflight()
			if resp.StatusCode != http.StatusOK || len(got) != len(big) {
				t.Fatalf("big response changed: %d %d", resp.StatusCode, len(got))
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" {
				t.Fatalf("ended=%+v", ended)
			}

			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Encoding", "br")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("compressed"))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended = h.assertPairs(t)
			if ended[1]["end"] != "unanswered" {
				t.Fatalf("bad encoding ended=%+v", ended[1])
			}

			// Slow python past answerWait ends unanswered without affecting caller.
			releaseSlow := make(chan struct{})
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				<-releaseSlow
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(base.Expect.Ask.Won))
			})
			slowDone := make(chan postResult, 1)
			go func() {
				slowDone <- h.tryPost(base.Body, nil)
			}()
			time.Sleep(settleAnswerWait + time.Second)
			synctest.Wait()
			h.waitInflight()
			ended = h.assertPairs(t)
			if ended[2]["end"] != "unanswered" {
				t.Fatalf("timed-out answer ended=%+v", ended[2])
			}
			close(releaseSlow)
			if res := <-slowDone; res.err != nil {
				t.Fatalf("slow python post failed: %v", res.err)
			} else if string(res.body) != base.Expect.Ask.Won {
				t.Fatalf("slow python answer changed: %q", res.body)
			}
			// It has no second end once Python finishes after all.
			h.assertPairs(t)
		})
	})

	t.Run("passed vs gap reasons and not_marked never gap", func(t *testing.T) {
		for _, tc := range []struct {
			name     string
			finished bool
			setup    func(*testing.T, *settleHarness)
			wantEnd  string
			wantAuth string
		}{
			{
				name: "not_taken passed", finished: false,
				setup: func(t *testing.T, h *settleHarness) {
					pol := buildSettlePolicy(t, base.Now, base.Rules, func(p *routingsnapshot.EdgePolicy) {
						ws := []string{"other-ws"}
						p.AsyncSettle.AdmissionWorkspaces = &ws
					})
					h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
				},
				wantEnd: "passed.not_taken", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "not_taken gap", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					pol := buildSettlePolicy(t, base.Now, base.Rules, func(p *routingsnapshot.EdgePolicy) {
						ws := []string{"other-ws"}
						p.AsyncSettle.AdmissionWorkspaces = &ws
					})
					h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
				},
				wantEnd: "gap.not_taken", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "no_row passed", finished: false,
				setup: func(t *testing.T, h *settleHarness) {
					delete(h.rows.by, base.Row.AuthorizationID)
				},
				wantEnd: "passed.no_row", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "no_row gap", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					delete(h.rows.by, base.Row.AuthorizationID)
				},
				wantEnd: "gap.no_row", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "no_provider_name gap", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					snap := buildSettleSnapshot(t, base.Now, "", "", "", "", nil)
					h.edge.poller.current.Store(hold(snap, routingsnapshot.Claims{CompiledAt: snap.CompiledAt, NotAfter: snap.NotAfter, SHA256: "empty"}))
				},
				wantEnd: "gap.no_provider_name", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "read expired gap", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					h.clock.setUnix(base.Settle.Expires)
					pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
					h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
				},
				wantEnd: "gap.ticket_expired", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "read decide_off gap when policy omits decide_route", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					dec := settleVectorNamed(t, "decide_non_stream")
					h.rows.by[dec.Row.AuthorizationID] = dec.Row.toSettleRow(t)
					pol := buildSettlePolicy(t, dec.Now, dec.Rules, func(p *routingsnapshot.EdgePolicy) {
						p.FastpathEdgeSettles.DecideRoute = nil
					})
					h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
				},
				wantEnd: "gap.decide_off", wantAuth: settleVectorNamed(t, "decide_non_stream").Settle.AuthorizationID,
			},
			{
				name: "not_marked never gap even when finished", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					unmarked := settleVectorNamed(t, "refuse_unmarked_row")
					r := unmarked.Row.toSettleRow(t)
					r.AuthorizationID = base.Row.AuthorizationID
					h.rows.by[base.Row.AuthorizationID] = r
				},
				wantEnd: "passed.not_marked", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "settled row when python answered win is gap.settled", finished: true,
				setup: func(t *testing.T, h *settleHarness) {
					settled := settleVectorNamed(t, "refuse_settled_normal")
					r := settled.Row.toSettleRow(t)
					r.AuthorizationID = base.Row.AuthorizationID
					h.rows.by[base.Row.AuthorizationID] = r
				},
				wantEnd: "gap.settled", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "settled row ordinary retry is passed.settled", finished: false,
				setup: func(t *testing.T, h *settleHarness) {
					settled := settleVectorNamed(t, "refuse_settled_normal")
					r := settled.Row.toSettleRow(t)
					r.AuthorizationID = base.Row.AuthorizationID
					h.rows.by[base.Row.AuthorizationID] = r
				},
				wantEnd: "passed.settled", wantAuth: base.Settle.AuthorizationID,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, nil, nil)
					tc.setup(t, h)
					body := base.Body
					wonBody := base.Expect.Ask.Won
					if strings.Contains(tc.name, "decide_off") {
						dec := settleVectorNamed(t, "decide_non_stream")
						body = dec.Body
						wonBody = dec.Expect.Ask.Won
					}
					if tc.finished {
						h.setPython(func(w http.ResponseWriter, r *http.Request) {
							w.WriteHeader(http.StatusOK)
							_, _ = w.Write([]byte(wonBody))
						})
					} else {
						h.setPython(func(w http.ResponseWriter, r *http.Request) {
							w.WriteHeader(http.StatusConflict)
							_, _ = w.Write([]byte(competingConflict409))
						})
					}
					h.post(t, body, nil)
					h.waitInflight()
					ended := h.assertPairs(t)
					if ended[0]["end"] != tc.wantEnd || ended[0]["authorization_id"] != tc.wantAuth {
						t.Fatalf("ended=%+v want end=%q auth=%q", ended[0], tc.wantEnd, tc.wantAuth)
					}
				})
			})
		}
	})

	t.Run("failed reasons whatever python says", func(t *testing.T) {
		for _, tc := range []struct {
			name     string
			setup    func(*testing.T, *settleHarness)
			wantEnd  string
			wantAuth string
		}{
			{
				name: "row_unread error",
				setup: func(t *testing.T, h *settleHarness) {
					h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
						return store.SettleRow{}, false, errors.New("spanner unavailable")
					}
				},
				wantEnd: "failed.row_unread", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "row_unread timeout",
				setup: func(t *testing.T, h *settleHarness) {
					h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
						<-ctx.Done()
						return store.SettleRow{}, false, ctx.Err()
					}
				},
				wantEnd: "failed.row_unread", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "no_snapshot",
				setup: func(t *testing.T, h *settleHarness) {
					h.edge.poller.current.Store(nil)
				},
				wantEnd: "failed.no_snapshot", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "no_admitter",
				setup: func(t *testing.T, h *settleHarness) {
					h.holder.Bind(nil)
				},
				wantEnd: "failed.no_admitter", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "panic in row read",
				setup: func(t *testing.T, h *settleHarness) {
					h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
						panic("boom in row read")
					}
				},
				wantEnd: "failed.panic", wantAuth: base.Settle.AuthorizationID,
			},
			{
				name: "panic in disposition",
				setup: func(t *testing.T, h *settleHarness) {
					h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
						panic("boom in disposition")
					}
				},
				wantEnd: "failed.panic", wantAuth: base.Settle.AuthorizationID,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, nil, nil)
					tc.setup(t, h)
					resp, body := h.post(t, base.Body, nil)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
						t.Fatalf("failure disturbed python answer: %d %q", resp.StatusCode, body)
					}
					ended := h.assertPairs(t)
					if ended[0]["end"] != tc.wantEnd || ended[0]["authorization_id"] != tc.wantAuth {
						t.Fatalf("ended=%+v want end=%q auth=%q", ended[0], tc.wantEnd, tc.wantAuth)
					}
				})
			})
		}
	})
}

type failingReader struct{}

func (failingReader) Read([]byte) (int, error) { return 0, errors.New("read broke") }
func (failingReader) Close() error             { return nil }

func TestSettleHasOneEndInEveryWayARequestEnds(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")

	t.Run("unreadable body returns 400 on answering path and logs failed.body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerWS := func(p *routingsnapshot.EdgePolicy) {
				ws := []string{base.Settle.WorkspaceID}
				p.FastpathEdgeSettles.AnswerWorkspaces = &ws
			}
			h := newSettleHarness(t, base, nil, answerWS, nil)
			req := httptest.NewRequest(http.MethodPost, settlePath, failingReader{})
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			h.waitInflight()
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400", rec.Code)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "failed.body" || ended[0]["authorization_id"] != "-" {
				t.Fatalf("ended=%+v", ended[0])
			}
			if len(h.pyRequests()) != 0 {
				t.Fatalf("unreadable body reached python")
			}
		})
	})

	t.Run("unreadable body on comparison path returns proxy answer and logs failed.body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			req := httptest.NewRequest(http.MethodPost, settlePath, failingReader{})
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			h.waitInflight()
			if rec.Code != http.StatusBadGateway {
				t.Fatalf("status %d, want 502", rec.Code)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "failed.body" || ended[0]["authorization_id"] != "-" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("body over maxBody streams to python and logs failed.body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			big := strings.Repeat("x", maxBody+5)
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`{"error":{"code":413}}`))
			})
			resp, _ := h.post(t, big, nil)
			h.waitInflight()
			if resp.StatusCode != http.StatusRequestEntityTooLarge {
				t.Fatalf("status %d", resp.StatusCode)
			}
			reqs := h.pyRequests()
			if len(reqs) != 1 {
				t.Fatalf("python saw %d requests, want 1", len(reqs))
			}
			h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", big, settlePostHeaders(nil), Absent)
			ended := h.assertPairs(t)
			if ended[0]["end"] != "failed.body" || ended[0]["authorization_id"] != "-" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("python not reached logs unanswered once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.upstream.Close()
			resp, _ := h.post(t, base.Body, nil)
			h.waitInflight()
			if resp.StatusCode != http.StatusBadGateway {
				t.Fatalf("status %d, want 502", resp.StatusCode)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("python answer cut in the middle logs unanswered once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				hj, ok := w.(http.Hijacker)
				if !ok {
					t.Error("no hijacker")
					return
				}
				conn, buf, err := hj.Hijack()
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = buf.WriteString("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"data\":")
				_ = buf.Flush()
				_ = conn.Close()
			})
			req, _ := http.NewRequest(http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			resp, err := h.client.Do(req)
			if err == nil {
				_, _ = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
			}
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" {
				t.Fatalf("cut response ended=%+v", ended[0])
			}
		})
	})

	t.Run("caller leaves before python answers logs unanswered once and does not cancel row read", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			pyArrived := make(chan struct{})
			pyRelease := make(chan struct{})
			rowStarted := make(chan struct{})
			rowRelease := make(chan struct{})
			var rowCtxErr error
			h.rows.hook = func(ctx context.Context, id string) (store.SettleRow, bool, error) {
				close(rowStarted)
				<-rowRelease
				rowCtxErr = ctx.Err()
				return base.Row.toSettleRow(t), true, nil
			}
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				close(pyArrived)
				select {
				case <-pyRelease:
				case <-r.Context().Done():
				}
			})
			ctx, cancel := context.WithCancel(context.Background())
			req, _ := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			done := make(chan error, 1)
			go func() {
				resp, err := h.client.Do(req)
				if resp != nil {
					_ = resp.Body.Close()
				}
				done <- err
			}()
			<-pyArrived
			<-rowStarted
			cancel()
			<-done
			synctest.Wait()
			// Row read must still be alive after the HTTP caller left.
			close(rowRelease)
			close(pyRelease)
			h.waitInflight()
			if rowCtxErr != nil {
				t.Fatalf("row read context was canceled by caller: %v", rowCtxErr)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("caller leaves mid-response body logs unanswered once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			flushed := make(chan struct{})
			donePy := make(chan struct{})
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"data":`))
				w.(http.Flusher).Flush()
				close(flushed)
				<-r.Context().Done()
				close(donePy)
			})
			ctx, cancel := context.WithCancel(context.Background())
			req, _ := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			resp, err := h.client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			<-flushed
			cancel()
			_ = resp.Body.Close()
			<-donePy
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("numbers increment across requests and logs contain no settle body or key", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			for range 3 {
				h.post(t, base.Body, nil)
			}
			h.waitInflight()
			ended := h.assertPairs(t)
			if len(ended) != 3 {
				t.Fatalf("got %d ended", len(ended))
			}
			all := h.logs.all()
			for _, forbidden := range []string{"key-vec-1", "Fixture Provider", "billing_snapshot", "settlement_ticket", "1000"} {
				if strings.Contains(all, forbidden) {
					t.Fatalf("forbidden string %q appeared in logs: %s", forbidden, all)
				}
			}
		})
	})

	t.Run("logs contain nothing that a settle says of its request", func(t *testing.T) {
		says := settleVectorNamed(t, "activity_whole")
		private := []string{"Example App", "tool_calls", "user-7", "session-7", "app.example", "cli-agent",
			"openai-python", "cpython", "read_timeout", "rlog_0123456789abcdef0123456789abcdef"}
		for _, word := range private {
			if !strings.Contains(says.Body, word) {
				t.Fatalf("the case doesn't say %q", word)
			}
		}
		// Its times, as numbers that stand alone: an id may hold the same digits.
		times := regexp.MustCompile(`(^|[^\w.])(1234|1\.234|321|0\.321)($|[^\w.])`)
		if found := times.FindAllString(says.Body, -1); len(found) != 2 {
			t.Fatalf("the case says the times %q", found)
		}
		// One that the edge takes, and one that it doesn't, which goes to the router.
		wrong := strings.Replace(says.Body, "https://app.example", "a line of app.example", 1)
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, says, nil, nil, nil)
			h.post(t, says.Body, nil)
			h.post(t, wrong, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if len(ended) != 2 {
				t.Fatalf("got %d ended", len(ended))
			}
			if _, reason := asyncsettle.Read([]byte(wrong), says.Rules.toAsyncRules(), says.Now); reason != asyncsettle.ReasonBody {
				t.Fatalf("the wrong one is read as %q", reason)
			}
			all := h.logs.all()
			for _, word := range private {
				if strings.Contains(all, word) {
					t.Errorf("%q appeared in logs: %s", word, all)
				}
			}
			if found := times.FindString(all); found != "" {
				t.Errorf("%q appeared in logs: %s", found, all)
			}
		})
	})
}

func TestSettlePassThroughMatchesSettlesNil(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		var offSeen, onSeen seen
		pyRespond := func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("X-Python-Custom", "keep-me")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(base.Expect.Ask.Won))
		}
		hOff := newSettleHarness(t, base, func(cfg *Config) { cfg.Settles = nil }, nil, nil)
		hOff.setPython(func(w http.ResponseWriter, r *http.Request) {
			offSeen = hOff.pyRequests()[len(hOff.pyRequests())-1]
			pyRespond(w, r)
		})
		hOn := newSettleHarness(t, base, nil, nil, nil)
		hOn.setPython(func(w http.ResponseWriter, r *http.Request) {
			onSeen = hOn.pyRequests()[len(hOn.pyRequests())-1]
			pyRespond(w, r)
		})

		compare := func(name string, makeReq func(baseURL string) *http.Request) {
			t.Helper()
			respOff, err := hOff.client.Do(makeReq(hOff.server.URL))
			if err != nil {
				t.Fatalf("%s off: %v", name, err)
			}
			bodyOff, _ := io.ReadAll(respOff.Body)
			respOff.Body.Close()

			respOn, err := hOn.client.Do(makeReq(hOn.server.URL))
			if err != nil {
				t.Fatalf("%s on: %v", name, err)
			}
			bodyOn, _ := io.ReadAll(respOn.Body)
			respOn.Body.Close()
			hOn.waitInflight()

			if respOff.StatusCode != respOn.StatusCode || !bytes.Equal(bodyOff, bodyOn) {
				t.Fatalf("%s caller response differs: off=(%d %q) on=(%d %q)",
					name, respOff.StatusCode, bodyOff, respOn.StatusCode, bodyOn)
			}
			for _, k := range []string{"Content-Type", "Content-Length", "X-Python-Custom"} {
				if !slices.Equal(respOff.Header.Values(k), respOn.Header.Values(k)) {
					t.Fatalf("%s caller header %s differs: off=%v on=%v", name, k, respOff.Header.Values(k), respOn.Header.Values(k))
				}
			}
			if offSeen.method != onSeen.method || offSeen.path != onSeen.path ||
				offSeen.query != onSeen.query || offSeen.verdict != onSeen.verdict ||
				offSeen.body != onSeen.body {
				t.Fatalf("%s python saw diff:\noff=%+v\non =%+v", name, offSeen, onSeen)
			}
			if len(offSeen.headers) != len(onSeen.headers) {
				t.Fatalf("%s python header sets differ:\noff=%v\non =%v", name, offSeen.headers, onSeen.headers)
			}
			for k, v := range offSeen.headers {
				if !slices.Equal(v, onSeen.headers[k]) {
					t.Fatalf("%s python header %s differs: off=%v on=%v", name, k, v, onSeen.headers[k])
				}
			}
		}

		compare("normal async-v1", func(u string) *http.Request {
			req, _ := http.NewRequest(http.MethodPost, u+settlePath+"?a=1;b=2", strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("X-Custom", "v1")
			return req
		})
		compare("chunked async-v1", func(u string) *http.Request {
			req, _ := http.NewRequest(http.MethodPost, u+settlePath, io.NopCloser(strings.NewReader(base.Body)))
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			return req
		})
		compare("empty body", func(u string) *http.Request {
			req, _ := http.NewRequest(http.MethodPost, u+settlePath, http.NoBody)
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			return req
		})
		compare("body over maxBody", func(u string) *http.Request {
			req, _ := http.NewRequest(http.MethodPost, u+settlePath, strings.NewReader(strings.Repeat("z", maxBody+7)))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			return req
		})
		// Also when the comparison panics.
		hOn.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) { panic("boom") }
		compare("when work panics", func(u string) *http.Request {
			req, _ := http.NewRequest(http.MethodPost, u+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			return req
		})
	})
}

func TestSettleWiresAndRouting(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)

		// Non-POST, wrong token, and /v1 path are not counted at all.
		req, _ := http.NewRequest(http.MethodGet, h.server.URL+settlePath, nil)
		req.Header.Set(TokenHeader, token)
		resp, _ := h.client.Do(req)
		resp.Body.Close()
		reqs := h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodGet, settlePath, "", "", req.Header, Absent)

		req, _ = http.NewRequest(http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
		req.Header.Set(TokenHeader, "wrong")
		req.Header.Set(settlementModeHeader, "async-v1")
		resp, _ = h.client.Do(req)
		resp.Body.Close()
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, req.Header, "")

		req, _ = http.NewRequest(http.MethodPost, h.server.URL+"/v1"+settlePath, strings.NewReader(base.Body))
		req.Header.Set(TokenHeader, token)
		req.Header.Set(settlementModeHeader, "async-v1")
		resp, _ = h.client.Do(req)
		resp.Body.Close()
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, "/v1"+settlePath, "", base.Body, req.Header, Absent)

		// older: no mode header.
		noModeHdrs := map[string]string{settlementModeHeader: ""}
		h.post(t, base.Body, noModeHdrs)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(noModeHdrs), Absent)

		// older: mode listed in Connection (dropped by proxy).
		connModeHdrs := map[string]string{"Connection": "keep-alive, X-TR-Settlement-Mode"}
		h.post(t, base.Body, connModeHdrs)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(connModeHdrs), Absent)

		// sync wire.
		syncHdrs := map[string]string{settlementModeHeader: "sync"}
		h.post(t, base.Body, syncHdrs)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(syncHdrs), Absent)

		// other: unknown value.
		v2Hdrs := map[string]string{settlementModeHeader: "v2"}
		h.post(t, base.Body, v2Hdrs)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(v2Hdrs), Absent)

		// other: duplicate async-v1 headers.
		req, _ = http.NewRequest(http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
		req.Header.Set(TokenHeader, token)
		req.Header.Add(settlementModeHeader, "async-v1")
		req.Header.Add(settlementModeHeader, "async-v1")
		resp, _ = h.client.Do(req)
		resp.Body.Close()
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, req.Header, Absent)

		// async-v1 with BootHeader passes through boot verification, not compared.
		sig := ed25519.Sign(h.bootPriv, Digest(http.MethodPost, settlePath, []byte(base.Body)))
		bootHdr := "kid=boot-1,sig=" + base64.RawURLEncoding.EncodeToString(sig)
		bootHdrs := map[string]string{BootHeader: bootHdr}
		h.post(t, base.Body, bootHdrs)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(bootHdrs), Verified)

		// async-v1 with BootHeader listed in Connection IS compared.
		connBootHdrs := map[string]string{BootHeader: bootHdr, "Connection": BootHeader}
		h.post(t, base.Body, connBootHdrs)
		h.waitInflight()
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(connBootHdrs), Absent)

		// async-v1 without rules held (policy has no FastpathEdgeSettles).
		noRulesPol := buildSettlePolicy(t, base.Now, base.Rules, func(p *routingsnapshot.EdgePolicy) {
			p.FastpathEdgeSettles = nil
		})
		h.edge.policy.current.Store(&heldPolicy{
			policy: noRulesPol,
			claims: routingsnapshot.PolicyClaims{IssuedAt: noRulesPol.IssuedAt, NotAfter: noRulesPol.NotAfter, SHA256: "nr"},
		})
		h.post(t, base.Body, nil)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)

		// async-v1 with policy absent (nil).
		h.edge.policy.current.Store(nil)
		h.post(t, base.Body, nil)
		reqs = h.pyRequests()
		h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)

		ended := h.assertPairs(t)
		if len(ended) != 3 || ended[0]["end"] != "same" ||
			ended[1]["end"] != "passed.no_rules" || ended[2]["end"] != "passed.no_rules" {
			t.Fatalf("expected one compared and two passed.no_rules: %+v", ended)
		}
		h.edge.settles.flush(false)
		lines := parsedLines(t, h.logs)
		if len(lines) != 1 || lines[0].Of != CountsSettles {
			t.Fatalf("counts lines: %+v", lines)
		}
		wantWires := map[string]int64{
			"older":    2,
			"sync":     1,
			"other":    2,
			"async_v1": 4,
			"no_rules": 2,
		}
		if lines[0].Counts["arrived"] != 3 || lines[0].Counts["answered"] != 0 ||
			!maps.Equal(lines[0].ByName["wires"], wantWires) ||
			!maps.Equal(lines[0].ByName["ends"], map[string]int64{"same": 1, "passed": 2}) ||
			!maps.Equal(lines[0].ByName["reasons"], map[string]int64{"no_rules": 2}) {
			t.Fatalf("counts=%+v want wires=%v", lines[0], wantWires)
		}
	})

	// Hold every named edge header rule (verdict replacement, forwarding and
	// hop-by-hop removal, pass-through headers, query preservation, and mode
	// absence) in both comparison mode and answering mode.
	refused := settleVectorNamed(t, "refuse_unmarked_row")
	for _, tc := range []struct {
		name   string
		polMut func(*routingsnapshot.EdgePolicy)
	}{
		{"comparison", nil},
		{"answering", func(p *routingsnapshot.EdgePolicy) {
			pct := int64(100)
			p.FastpathEdgeSettles.AnswerPercent = &pct
		}},
	} {
		t.Run("handoff_headers_"+tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newSettleHarness(t, refused, nil, tc.polMut, nil)
				for _, modeVal := range []string{"async-v1", "sync", ""} {
					hdrs := map[string]string{
						settlementModeHeader: modeVal,
						VerdictHeader:        string(Verified),
						"Forwarded":          "for=192.0.2.1",
						"X-Forwarded-For":    "192.0.2.1",
						"X-Forwarded-Host":   "spoof.example",
						"X-Forwarded-Proto":  "https",
						"Connection":         "X-Drop-Me",
						"X-Drop-Me":          "drop-val",
						"X-Caller-Trace":     "trace-" + tc.name,
					}
					req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath+"?a=1;b=2", strings.NewReader(refused.Body))
					if err != nil {
						t.Fatal(err)
					}
					req.Header = settlePostHeaders(hdrs)
					res := h.doRequest(req)
					if res.err != nil {
						t.Fatal(res.err)
					}
					h.waitInflight()
					reqs := h.pyRequests()
					h.assertHandoff(t, reqs[len(reqs)-1], http.MethodPost, settlePath, "a=1;b=2", refused.Body, req.Header, Absent)
				}
			})
		})
	}
}

func TestSettleAtOnceNeverWaits(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.Settles.AtOnce = 2
			cfg.Settles.ReadWithin = 10 * time.Second
		}, nil, nil)
		started := make(chan struct{}, 2)
		release := make(chan struct{})
		var releaseOnce sync.Once
		unblock := func() { releaseOnce.Do(func() { close(release) }) }
		defer func() {
			unblock()
			h.waitInflight()
		}()
		var calls atomic.Int32
		h.rows.hook = func(ctx context.Context, id string) (store.SettleRow, bool, error) {
			if calls.Add(1) <= 2 {
				started <- struct{}{}
				<-release
			}
			return base.Row.toSettleRow(t), true, nil
		}
		// Requests 1 and 2 pass to Python at once while their goroutines block in ReadSettleRow.
		h.post(t, base.Body, nil)
		h.post(t, base.Body, nil)
		<-started
		<-started

		// Request 3 must not wait for a turn and ends failed.busy at once.
		resp, body := h.post(t, base.Body, nil)
		if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
			t.Fatalf("busy request disturbed python: %d %q", resp.StatusCode, body)
		}
		synctest.Wait()
		ended := h.linesWith("fastpath.settle_apart ")
		if len(ended) != 1 || logFields(ended[0])["end"] != "failed.busy" ||
			logFields(ended[0])["authorization_id"] != "-" {
			t.Fatalf("expected immediate failed.busy, got %v", ended)
		}

		// Release the first two, then request 4 gets a turn and ends same.
		unblock()
		h.waitInflight()
		h.post(t, base.Body, nil)
		h.waitInflight()

		pairs := h.assertPairs(t)
		if pairs[0]["end"] != "same" || pairs[1]["end"] != "same" ||
			pairs[2]["end"] != "failed.busy" || pairs[3]["end"] != "same" {
			t.Fatalf("pairs=%+v", pairs)
		}
	})
}

func TestWaitSettlesWaitsForArrivedRequests(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.Settles.ReadWithin = 5 * time.Second
			cfg.ShadowEvery = time.Minute
		}, nil, nil)
		// Do not poll snapshot/policy over the test server during Run.
		h.edge.poller.cfg.Interval = time.Hour
		h.edge.policy.cfg.Interval = time.Hour

		dispEntered := make(chan struct{})
		dispRelease := make(chan struct{})
		var releaseOnce sync.Once
		unblock := func() { releaseOnce.Do(func() { close(dispRelease) }) }
		origDisp := h.admitter.dispFn
		h.admitter.dispFn = func(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			close(dispEntered)
			<-dispRelease
			return origDisp(ctx, d)
		}

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			h.edge.Run(runCtx)
			close(runDone)
		}()
		defer func() {
			unblock()
			cancelRun()
			<-runDone
		}()

		h.post(t, base.Body, nil)
		<-dispEntered
		cancelRun()
		<-runDone
		waited := make(chan struct{})
		go func() {
			h.edge.WaitSettles(context.Background())
			close(waited)
		}()
		synctest.Wait()
		select {
		case <-waited:
			t.Fatal("WaitSettles returned before the settle had its end")
		default:
		}
		if lines := h.linesWith(settlesTotalPrefix); len(lines) != 0 {
			t.Fatalf("the last totals were written with a settle still open: %q", lines)
		}

		unblock()
		<-waited
		ended := h.assertPairs(t)
		if len(ended) != 1 || ended[0]["end"] != "same" {
			t.Fatalf("ended=%+v", ended)
		}
		lines := parsedLines(t, h.logs)
		if len(lines) != 1 || lines[0].Of != CountsSettles || lines[0].Counts["arrived"] != 1 ||
			lines[0].ByName["ends"]["same"] != 1 {
			t.Fatalf("final flush counts: %+v", lines)
		}
		wantTotal := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
			strconv.FormatInt(base.Now*1000, 10) + ` totals={"arrived":1,"same":1} held_back={}`
		if got := h.linesWith(settlesTotalPrefix); len(got) != 1 || got[0] != wantTotal {
			t.Fatalf("last totals %q, want %q", got, wantTotal)
		}
	})
}

// TestSettleTotalsAreWholeInEachLine: a minute's line has all that the process
// counted since it started, so that the next one has what a lost one had, while
// the counts beside it are the minute's alone.
func TestSettleTotalsAreWholeInEachLine(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		s := h.edge.settles
		totals := func() map[string]string {
			return logFields(h.linesWith(settlesTotalPrefix)[len(h.linesWith(settlesTotalPrefix))-1])
		}
		s.flush(false)
		if f := totals(); f["totals"] != "{}" || f["last"] != "0" || f["metric"] != "edge_settles" {
			t.Fatalf("before any settle: %v", f)
		}
		h.post(t, base.Body, nil)
		h.waitInflight()
		s.flush(false)
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(competingConflict409))
		})
		h.post(t, base.Body, nil)
		h.waitInflight()
		s.flush(false)
		if f := totals(); f["totals"] != `{"arrived":2,"lost":1,"same":1}` || f["last"] != "0" {
			t.Fatalf("after two: %v", f)
		}
		lines := parsedLines(t, h.logs)
		if last := lines[len(lines)-1]; last.Counts["arrived"] != 1 || last.ByName["ends"]["lost"] != 1 || last.ByName["ends"]["same"] != 0 {
			t.Fatalf("the minute's own counts: %+v", last)
		}
		h.assertPairs(t)
	})
}

// TestSettleTotalsHaveTheirTimeUnderTheCountsLock: a day's end falls between two
// lines, so a settle counted after a line's time and in its totals would be taken out
// of the day that it is of.
func TestSettleTotalsHaveTheirTimeUnderTheCountsLock(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		s := h.edge.settles
		at, held := time.UnixMilli(1_788_307_200_123), []bool{}
		s.clock = func() time.Time {
			free := s.mu.TryLock()
			if free {
				s.mu.Unlock()
			}
			held = append(held, !free)
			return at
		}
		s.flush(false)
		lines := h.linesWith(settlesTotalPrefix)
		if f := logFields(lines[len(lines)-1]); !slices.Equal(held, []bool{true}) || f["at_ms"] != "1788307200123" {
			t.Fatalf("the clock was read with the lock held: %v; the line: %v", held, f)
		}
	})
}

// TestSettleEndsThatHaveALine: one that was not compared though it was in the
// comparison's scope is looked up by its authorization, so it has a line. One that
// was compared, that the edge answered, or that is out of scope has its count alone.
func TestSettleEndsThatHaveALine(t *testing.T) {
	for word, want := range map[string]bool{
		"undecided": true, "unanswered": true, "lost": true, "expired": true, "no_verdict": true,
		"gap.not_let_in": true, "gap.other": true, "failed.busy": true, "failed.panic": true,
		"same": false, "differs": false, "answered": false, "asked.retry": false, "passed.not_marked": false, "": false,
	} {
		if got := settleApart(word); got != want {
			t.Errorf("%q has a line: %v, want %v", word, got, want)
		}
	}
}

// TestSettleTotalsKeepTheirLineShort: however many words there are, a line has
// some sixty, and a settle is still counted, and told of, by the word that has it.
func TestSettleTotalsKeepTheirLineShort(t *testing.T) {
	logs := &logLines{}
	s, err := newSettles(SettleConfig{}, time.Now, logs.logf, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	const many = maxSettleReasons + 10
	for i := range many {
		req := s.beginRequest()
		req.finish("gwa-1", fmt.Sprintf("gap.reason_%d", i))
		s.inflight.Done()
	}
	var ends int64
	for word, n := range s.totals {
		if word != "arrived" {
			ends += n
		}
	}
	// arrived, the words there is room for, and the one for the rest.
	if len(s.totals) != maxSettleReasons+1 || ends != many || s.totals["arrived"] != many || s.totals["gap.other"] != many-maxSettleReasons+1 {
		t.Fatalf("%d words, %d ends: %v", len(s.totals), ends, s.totals)
	}
	s.waitAparts()
	last := logs.with("fastpath.settle_apart ")
	if f := logFields(last[len(last)-1]); len(last) != many || f["end"] != "gap.other" || f["number"] != strconv.Itoa(many-maxSettleReasons+1) {
		t.Fatalf("%d lines, the last %v", len(last), f)
	}
}

// withRequestID is c with id as its authorization's gateway_request_id.
func withRequestID(t *testing.T, c settleVectorCase, id string) settleVectorCase {
	t.Helper()
	tree, err := pyjson.Decode([]byte(*c.Row.Payload))
	payload, _ := tree.(pyjson.Object)
	if err != nil || payload == nil {
		t.Fatalf("%s: its payload cannot be read: %v", c.Name, err)
	}
	payload = slices.DeleteFunc(payload, func(m pyjson.Member) bool { return m.Key == "gateway_request_id" })
	canonical, err := pyjson.Canonical(append(payload, pyjson.Member{Key: "gateway_request_id", Value: id}))
	if err != nil {
		t.Fatal(err)
	}
	text := string(canonical)
	c.Row.GatewayRequestID, c.Row.Payload = &id, &text
	return c
}

// requestIDForms are the two forms of a record that may stand for each other:
// neither its generation nor its activity row names a gateway request id, and both
// name id. It does not matter which of them full is.
func requestIDForms(t *testing.T, full []byte, id string) (without, with string) {
	t.Helper()
	const none = `\"gateway_request_id\":null`
	given := `\"gateway_request_id\":\"` + id + `\"`
	without = inRecordRows(string(full), func(rows string) string {
		rows = strings.ReplaceAll(rows, given, none)
		if n := strings.Count(rows, none); n != 2 {
			t.Fatalf("the record says a request id in %d places, want its generation and its activity row: %s", n, full)
		}
		return rows
	})
	return without, inRecordRows(without, func(rows string) string { return strings.ReplaceAll(rows, none, given) })
}

// inRecordRows is the record full with its generation and activity row changed,
// and its authorization before them as it is, whose payload names the id too.
func inRecordRows(full string, change func(rows string) string) string {
	at := strings.Index(full, `"generation":{`)
	return full[:at] + change(full[at:])
}

// TestSettleRecordsMayDifferInTheRequestID: the edge and Python do not learn in the
// same moment to write the authorization's gateway_request_id into the generation
// and the activity row of an async-v1 settle. A record that has it in both and one
// that has it in neither are the same settle's. Nothing else about it is let by.
func TestSettleRecordsMayDifferInTheRequestID(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	const id, another = "rlog_0123456789abcdef0123456789abcdef", "rlog_ffffffffffffffffffffffffffffffff"
	charge := fmt.Sprintf(`"charge":%d`, base.Expect.Ask.Charge)
	for _, tc := range []struct {
		name  string
		other func(without, with string) string // Python's record
		end   string
	}{
		{"in neither", func(without, _ string) string { return without }, "same"},
		{"in both", func(_, with string) string { return with }, "same"},
		{"another's", func(_, with string) string {
			return inRecordRows(with, func(rows string) string { return strings.ReplaceAll(rows, id, another) })
		}, "differs"},
		{"in both, and another charge", func(_, with string) string { return strings.Replace(with, charge, charge+"0", 1) }, "differs"},
		{"in neither, and another charge", func(without, _ string) string { return strings.Replace(without, charge, charge+"0", 1) }, "differs"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				c := withRequestID(t, base, id)
				row, _, ours, _ := withSealedEnvelope(t, c, "lease-request-id")
				without, with := requestIDForms(t, ours, id)
				theirs := tc.other(without, with)
				if tc.end == "differs" && (theirs == without || theirs == with) {
					t.Fatal("the other record is not the one meant")
				}
				digest := sha256.Sum256([]byte(theirs))
				h := newSettleHarness(t, c, nil, nil, nil)
				h.rows.by[row.AuthorizationID] = row
				h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
					return frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "settled",
						Cost: c.Expect.Ask.Charge, CostKnown: true, Digest: digest[:]}
				}
				h.post(t, c.Body, nil)
				h.waitInflight()
				ended, lines := h.assertPairs(t), h.linesWith(settleDiffPrefix)
				if ended[0]["end"] != tc.end || (len(lines) > 0) != (tc.end == "differs") {
					t.Fatalf("ended %+v with the lines %v, want %s", ended, lines, tc.end)
				}
			})
		})
	}
}

// A settle that says its activity has one record: a reader of that member writes
// the id. So one without it, or with it where the settle's own is another, differs.
func TestARecordWithAnActivityHasOneRequestID(t *testing.T) {
	whole := settleVectorNamed(t, "activity_whole")
	const id = "rlog_0123456789abcdef0123456789abcdef" // the one that the case says
	if !strings.Contains(whole.Body, id) {
		t.Fatal("the case says another id")
	}
	for name, end := range map[string]string{"with": "same", "without": "differs"} {
		t.Run(name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				c := withRequestID(t, whole, id)
				row, _, ours, _ := withSealedEnvelope(t, c, "lease-request-id")
				without, with := requestIDForms(t, ours, id)
				if string(ours) != with {
					t.Fatal("the edge's record doesn't have it in both rows")
				}
				digest := sha256.Sum256([]byte(map[string]string{"with": with, "without": without}[name]))
				h := newSettleHarness(t, c, nil, nil, nil)
				h.rows.by[row.AuthorizationID] = row
				h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
					return frontdoor.DispositionAnswer{Status: frontdoor.Settled, Outcome: "settled",
						Cost: c.Expect.Ask.Charge, CostKnown: true, Digest: digest[:]}
				}
				h.post(t, c.Body, nil)
				h.waitInflight()
				ended, lines := h.assertPairs(t), h.linesWith(settleDiffPrefix)
				if ended[0]["end"] != end || (len(lines) > 0) != (end == "differs") {
					t.Fatalf("ended %+v with the lines %v, want %s", ended, lines, end)
				}
			})
		})
	}
}

// The same rule, from either side: whichever of the two forms the edge's own
// record has. Each has the other, and a record that is neither has none.
func TestOtherRequestIDDigest(t *testing.T) {
	const id, another = "rlog_fedcba9876543210fedcba9876543210", "rlog_ffffffffffffffffffffffffffffffff"
	is := func(got []byte, want string) bool {
		digest := sha256.Sum256([]byte(want))
		return bytes.Equal(got, digest[:])
	}
	held := 0
	for _, c := range settleVectors(t) {
		if c.Expect.Ask == nil || c.Settle == nil {
			continue
		}
		c = withRequestID(t, c, id)
		settle := c.Settle.toAsyncSettle()
		ask, why := asyncsettle.Compose(&settle, c.Row.toSettleRow(t), c.ProviderName)
		if why != asyncsettle.ReasonNone {
			t.Fatalf("%s: %s", c.Name, why)
		}
		without, with := requestIDForms(t, ask.Settle.Full, id)
		if !is(otherRequestIDDigest([]byte(without)), with) || !is(otherRequestIDDigest([]byte(with)), without) {
			t.Errorf("%s: the two forms of its record are not known as the same settle's", c.Name)
		}
		held++
	}
	if held < 50 {
		t.Fatalf("%d shared settles have a record, want 50 or more", held)
	}

	_, _, ours, _ := withSealedEnvelope(t, withRequestID(t, settleVectorNamed(t, "chat_stream_minimal"), id), "lease-request-id")
	without, with := requestIDForms(t, ours, id)
	accented := func(full string) string { return strings.Replace(full, `"kind":"settle"`, `"kind":"s\u00e9ttle"`, 1) }
	if accented(with) == with || !is(otherRequestIDDigest([]byte(accented(without))), accented(with)) {
		t.Error("a letter that is not ASCII is not written as Python writes it")
	}
	const none = `\"gateway_request_id\":null`
	given := `\"gateway_request_id\":\"` + id + `\"`
	// The rows with old replaced by new in the first of the two, the last, or both.
	put := func(full, which, old, new string) string {
		return inRecordRows(full, func(rows string) string {
			first, last := strings.Index(rows, old), strings.LastIndex(rows, old)
			if first < 0 || first == last {
				t.Fatalf("%q is not in both rows", old)
			}
			if which != "first" {
				rows = rows[:last] + new + rows[last+len(old):]
			}
			if which != "last" {
				rows = rows[:first] + new + rows[first+len(old):]
			}
			return rows
		})
	}
	others := strings.Replace(given, id, another, 1)
	for name, full := range map[string]string{
		"the first row alone names it":      put(without, "first", none, given),
		"the last row alone names it":       put(without, "last", none, given),
		"both name another's":               put(with, "both", given, others),
		"the first row names another's":     put(with, "first", given, others),
		"the last row names another's":      put(with, "last", given, others),
		"another's and none":                put(without, "first", none, others),
		"none and another's":                put(without, "last", none, others),
		"both name no text":                 put(without, "both", none, `\"gateway_request_id\":7`),
		"both name an empty one":            put(without, "both", none, `\"gateway_request_id\":\"\"`),
		"the first row says nothing of one": put(without, "first", none, `\"gateway_request\":null`),
		"the last row says nothing of one":  put(without, "last", none, `\"gateway_request\":null`),
		"a row is no JSON":                  put(without, "last", none, `gateway_request_id`),
		"the authorization has none":        strings.Replace(without, `"gateway_request_id":"`+id+`"`, `"gateway_request_id":null`, 1),
		"the authorization's is empty":      strings.Replace(without, `"gateway_request_id":"`+id+`"`, `"gateway_request_id":""`, 1),
		"it is cut off":                     without[:len(without)-1],
		"it is no record":                   `{"authorization":{"gateway_request_id":"` + id + `"}}`,
		"it is nothing":                     "",
	} {
		if full == without || full == with {
			t.Fatalf("%s: the record is not the one meant", name)
		}
		if got := otherRequestIDDigest([]byte(full)); got != nil {
			t.Errorf("%s: it has another form", name)
		}
	}
}

func TestSettleLateRecordLookup(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")

	makeDiffHarness := func(t *testing.T, leaseAuthID string) (*settleHarness, []byte, []byte) {
		t.Helper()
		row, _, ourFull, _ := withSealedEnvelope(t, base, leaseAuthID)
		otherFull := strings.Replace(string(ourFull), `"shard":16`, `"shard":9`, 1)
		otherSum := sha256.Sum256([]byte(otherFull))
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.ShadowEvery = time.Minute
		}, nil, nil)
		h.rows.by[row.AuthorizationID] = row
		h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled",
				Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
			}
		}
		return h, []byte(otherFull), otherSum[:]
	}

	t.Run("the line is written before the end is counted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			row, _, ourFull, _ := withSealedEnvelope(t, base, "lease-order-1")
			otherSum := sha256.Sum256([]byte(strings.Replace(string(ourFull), `"shard":16`, `"shard":9`, 1)))
			var h *settleHarness
			var counted []int64 // how many differences were counted as each one's line was written
			h = newSettleHarness(t, base, func(cfg *Config) {
				cfg.Settles.LogDiff = func(line string) {
					if strings.HasPrefix(line, "fastpath.settle_differs ") {
						h.edge.settles.mu.Lock()
						counted = append(counted, h.edge.settles.totals["differs"])
						h.edge.settles.mu.Unlock()
					}
				}
			}, nil, nil)
			h.rows.by[row.AuthorizationID] = row
			h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled",
					Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
				}
			}
			h.post(t, base.Body, nil)
			h.waitInflight()
			if h.edge.settles.totals["differs"] != 1 || !slices.Equal(counted, []int64{0}) {
				t.Fatalf("%d differences, %v counted when their lines were written; want 1 and [0]", h.edge.settles.totals["differs"], counted)
			}
		})
	})

	t.Run("found on flush 2 in ReadStaged", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, otherFull, otherSum := makeDiffHarness(t, "lease-late-1")
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			// The difference has its line before anything is looked up, so a
			// node that stops during the lookups has written it.
			early := -1
			h.records.stagedHook = func(context.Context, string, []byte) (store.StagedRecord, bool, error) {
				early = len(h.linesWith(settleDiffPrefix))
				return store.StagedRecord{}, false, nil
			}
			h.post(t, base.Body, nil)
			h.waitInflight()
			if early != 1 {
				t.Fatalf("%d difference lines at the first lookup, want 1", early)
			}
			h.records.mu.Lock()
			h.records.stagedHook = nil
			h.records.mu.Unlock()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatal("logged the members before record arrived")
			}
			// Flush 1 (attempt 2): still missing.
			time.Sleep(time.Minute)
			synctest.Wait()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatal("logged differs on flush 1 while still missing")
			}
			// Record arrives before flush 2 (attempt 3).
			h.records.putStaged("lease-late-1", otherSum, otherFull)
			time.Sleep(time.Minute)
			synctest.Wait()
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "activity.shard" {
				t.Fatalf("flush 2 diffs=%v", diffs)
			}
			lines := h.linesWith(settleDiffPrefix)
			if len(lines) != 1 || logFields(lines[0])["what"] != "record" || logFields(lines[0])["members"] != "-" {
				t.Fatalf("difference lines=%v, want the one of the start", lines)
			}
			cancelRun()
			<-runDone
		})
	})

	t.Run("found on flush 3 in ReadLeaseRecords", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, otherFull, otherSum := makeDiffHarness(t, "lease-late-2")
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			time.Sleep(2 * time.Minute)
			synctest.Wait()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatal("logged differs too early")
			}
			h.records.putRecord("lease-late-2", otherSum, otherFull)
			time.Sleep(time.Minute)
			synctest.Wait()
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "activity.shard" {
				t.Fatalf("flush 3 diffs=%v", diffs)
			}
			cancelRun()
			<-runDone
		})
	})

	t.Run("gives up after five tries total with members=unread", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-3")
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			// Attempt 1 immediate + flushes 1, 2, 3 = 4 attempts: still pending.
			time.Sleep(3 * time.Minute)
			synctest.Wait()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatalf("gave up before 5 tries: %v", h.linesWith(settleMembersPrefix))
			}
			// Flush 4 = attempt 5: gives up.
			time.Sleep(time.Minute)
			synctest.Wait()
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("attempt 5 diffs=%v", diffs)
			}
			if h.records.stagedCalls.Load() != 5 || h.records.recordCalls.Load() != 5 {
				t.Fatalf("calls staged=%d records=%d, want 5 each", h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			cancelRun()
			<-runDone
		})
	})

	t.Run("a lookup that completed is a try though the stop came after it", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-4")
			runCtx, cancelRun := context.WithCancel(context.Background())
			// The fifth lookup of the lease's records completes with a miss, and the
			// minute worker's ctx ends as it returns.
			h.records.mu.Lock()
			h.records.recordsHook = func(context.Context, []string) (map[string]store.LeaseRecord, error) {
				if h.records.recordCalls.Load() == maxRecordDiffTries {
					cancelRun()
				}
				return map[string]store.LeaseRecord{}, nil
			}
			h.records.mu.Unlock()
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			// Attempt 1 at once, then flushes 1 to 4.
			time.Sleep(4 * time.Minute)
			synctest.Wait()
			select {
			case <-runDone:
			default:
				t.Fatalf("minute worker did not stop on fifth lookup: staged=%d records=%d",
					h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			// Its five tries are spent, so the stop's final lookups make none more.
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("diffs=%v, want one members=unread", diffs)
			}
			if h.records.stagedCalls.Load() != maxRecordDiffTries || h.records.recordCalls.Load() != maxRecordDiffTries {
				t.Fatalf("calls staged=%d records=%d, want %d each", h.records.stagedCalls.Load(),
					h.records.recordCalls.Load(), maxRecordDiffTries)
			}
		})
	})

	t.Run("a lookup that the stop cut short is not a try", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-5")
			runCtx, cancelRun := context.WithCancel(context.Background())
			// The fifth lookup is cut short by the minute worker's stop.
			h.records.mu.Lock()
			h.records.stagedHook = func(ctx context.Context, _ string, _ []byte) (store.StagedRecord, bool, error) {
				if h.records.stagedCalls.Load() == maxRecordDiffTries {
					cancelRun()
					<-ctx.Done()
					return store.StagedRecord{}, false, ctx.Err()
				}
				return store.StagedRecord{}, false, nil
			}
			h.records.mu.Unlock()
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			time.Sleep(4 * time.Minute)
			synctest.Wait()
			select {
			case <-runDone:
			default:
				t.Fatalf("minute worker did not stop on fifth lookup: staged=%d records=%d",
					h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			// It said nothing, so the stop's final lookups make it again, and then give up.
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("diffs=%v, want one members=unread", diffs)
			}
			if h.records.stagedCalls.Load() != maxRecordDiffTries+1 || h.records.recordCalls.Load() != maxRecordDiffTries {
				t.Fatalf("calls staged=%d records=%d, want %d and %d", h.records.stagedCalls.Load(),
					h.records.recordCalls.Load(), maxRecordDiffTries+1, maxRecordDiffTries)
			}
		})
	})

	t.Run("a fifth ReadStaged store error is a try though the stop came after it", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-err-staged")
			runCtx, cancelRun := context.WithCancel(context.Background())
			h.records.mu.Lock()
			h.records.stagedHook = func(context.Context, string, []byte) (store.StagedRecord, bool, error) {
				if h.records.stagedCalls.Load() == maxRecordDiffTries {
					cancelRun()
					return store.StagedRecord{}, false, status.Error(codes.Unavailable, "store unavailable")
				}
				return store.StagedRecord{}, false, nil
			}
			h.records.mu.Unlock()
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			time.Sleep(4 * time.Minute)
			synctest.Wait()
			select {
			case <-runDone:
			default:
				t.Fatalf("minute worker did not stop on fifth lookup: staged=%d records=%d",
					h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			// Five tries are spent, so shutdown makes no sixth lookup.
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("diffs=%v, want one members=unread", diffs)
			}
			if h.records.stagedCalls.Load() != maxRecordDiffTries || h.records.recordCalls.Load() != maxRecordDiffTries-1 {
				t.Fatalf("calls staged=%d records=%d, want %d and %d", h.records.stagedCalls.Load(),
					h.records.recordCalls.Load(), maxRecordDiffTries, maxRecordDiffTries-1)
			}
		})
	})

	t.Run("a fifth ReadLeaseRecords store error is a try though the stop came after it", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-err-records")
			runCtx, cancelRun := context.WithCancel(context.Background())
			h.records.mu.Lock()
			h.records.recordsHook = func(context.Context, []string) (map[string]store.LeaseRecord, error) {
				if h.records.recordCalls.Load() == maxRecordDiffTries {
					cancelRun()
					return nil, errors.New("independent store failure")
				}
				return map[string]store.LeaseRecord{}, nil
			}
			h.records.mu.Unlock()
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			time.Sleep(4 * time.Minute)
			synctest.Wait()
			select {
			case <-runDone:
			default:
				t.Fatalf("minute worker did not stop on fifth lookup: staged=%d records=%d",
					h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			// Five tries are spent, so shutdown makes no sixth lookup.
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("diffs=%v, want one members=unread", diffs)
			}
			if h.records.stagedCalls.Load() != maxRecordDiffTries || h.records.recordCalls.Load() != maxRecordDiffTries {
				t.Fatalf("calls staged=%d records=%d, want %d each", h.records.stagedCalls.Load(),
					h.records.recordCalls.Load(), maxRecordDiffTries)
			}
		})
	})

	t.Run("a fifth gRPC canceled lookup with stopped parent is not a try", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-grpc-canceled")
			runCtx, cancelRun := context.WithCancel(context.Background())
			h.records.mu.Lock()
			h.records.recordsHook = func(context.Context, []string) (map[string]store.LeaseRecord, error) {
				if h.records.recordCalls.Load() == maxRecordDiffTries {
					cancelRun()
					return nil, fmt.Errorf("read lease records: %w", status.Error(codes.Canceled, "canceled"))
				}
				return map[string]store.LeaseRecord{}, nil
			}
			h.records.mu.Unlock()
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			time.Sleep(4 * time.Minute)
			synctest.Wait()
			select {
			case <-runDone:
			default:
				t.Fatalf("minute worker did not stop on fifth lookup: staged=%d records=%d",
					h.records.stagedCalls.Load(), h.records.recordCalls.Load())
			}
			// Interrupted by stop, so shutdown retries once more and then gives up.
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("diffs=%v, want one members=unread", diffs)
			}
			if h.records.stagedCalls.Load() != maxRecordDiffTries+1 || h.records.recordCalls.Load() != maxRecordDiffTries+1 {
				t.Fatalf("calls staged=%d records=%d, want %d each", h.records.stagedCalls.Load(),
					h.records.recordCalls.Load(), maxRecordDiffTries+1)
			}
		})
	})

	t.Run("at most sixteen pending settles", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-cap")
			for range 16 {
				h.post(t, base.Body, nil)
			}
			h.waitInflight()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatalf("first 16 should stay pending, got %v", h.linesWith(settleMembersPrefix))
			}
			// 17th cannot wait and logs members=unread at once.
			h.post(t, base.Body, nil)
			h.waitInflight()
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("17th settle diffs=%v", diffs)
			}
		})
	})

	t.Run("the wait at shutdown writes the differences that waited for a record", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, _, _ := makeDiffHarness(t, "lease-late-shutdown")
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.post(t, base.Body, nil)
			h.waitInflight()
			if len(h.linesWith(settleMembersPrefix)) != 0 {
				t.Fatal("logged differs before shutdown")
			}
			cancelRun()
			<-runDone
			h.edge.WaitSettles(context.Background())
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "unread" {
				t.Fatalf("shutdown diffs=%v", diffs)
			}
		})
	})

	t.Run("panic in ReadStaged keeps end=differs and retries cleanly", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h, otherFull, otherSum := makeDiffHarness(t, "lease-late-panic")
			runCtx, cancelRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				h.edge.settles.run(runCtx)
				close(runDone)
			}()
			defer func() {
				cancelRun()
				<-runDone
			}()
			h.records.stagedHook = func(context.Context, string, []byte) (store.StagedRecord, bool, error) {
				panic("records boom")
			}
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if len(ended) != 1 || ended[0]["end"] != "differs" {
				t.Fatalf("ended=%+v", ended)
			}
			// Next flush finds the record once the panic clears.
			h.records.mu.Lock()
			h.records.stagedHook = nil
			h.records.mu.Unlock()
			h.records.putStaged("lease-late-panic", otherSum, otherFull)
			time.Sleep(time.Minute)
			synctest.Wait()
			diffs := h.linesWith(settleMembersPrefix)
			if len(diffs) != 1 || logFields(diffs[0])["members"] != "activity.shard" {
				t.Fatalf("diffs after panic=%v", diffs)
			}
			cancelRun()
			<-runDone
		})
	})
}

func TestIsContextError(t *testing.T) {
	tests := []struct {
		name string
		err  error
		want bool
	}{
		{"nil", nil, false},
		{"context canceled", context.Canceled, true},
		{"context deadline", context.DeadlineExceeded, true},
		{"wrapped context canceled", fmt.Errorf("read: %w", context.Canceled), true},
		{"wrapped context deadline", fmt.Errorf("read: %w", context.DeadlineExceeded), true},
		{"grpc canceled", status.Error(codes.Canceled, "canceled"), true},
		{"grpc deadline", status.Error(codes.DeadlineExceeded, "deadline"), true},
		{"wrapped grpc canceled", fmt.Errorf("rpc: %w", status.Error(codes.Canceled, "canceled")), true},
		{"wrapped grpc deadline", fmt.Errorf("rpc: %w", status.Error(codes.DeadlineExceeded, "deadline")), true},
		{"grpc unavailable", status.Error(codes.Unavailable, "down"), false},
		{"grpc internal", status.Error(codes.Internal, "boom"), false},
		{"plain error", errors.New("boom"), false},
	}
	for _, tc := range tests {
		if got := isContextError(tc.err); got != tc.want {
			t.Errorf("%s: isContextError(%v) = %v, want %v", tc.name, tc.err, got, tc.want)
		}
	}
}

func TestSettleAnsweringAndEveryWayOut(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	// Confirm base.Settle.AuthorizationID is not in the held-back hundredth.
	if marks.HeldBack(base.Settle.AuthorizationID, marks.StepAnswers) {
		t.Fatalf("base vector %s happens to be held back", base.Settle.AuthorizationID)
	}
	answerAll := func(p *routingsnapshot.EdgePolicy) {
		ws := []string{base.Settle.WorkspaceID}
		p.FastpathEdgeSettles.AnswerWorkspaces = &ws
	}

	t.Run("answered by edge via AnswerWorkspaces and AnswerPercent", func(t *testing.T) {
		for _, mode := range []string{"workspaces", "percent"} {
			t.Run(mode, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					mut := answerAll
					if mode == "percent" {
						mut = func(p *routingsnapshot.EdgePolicy) {
							pct := int64(100)
							p.FastpathEdgeSettles.AnswerPercent = &pct
						}
					}
					h := newSettleHarness(t, base, nil, mut, nil)
					resp, body := h.post(t, base.Body, nil)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won ||
						resp.Header.Get("Content-Type") != "application/json" ||
						resp.Header.Get("Content-Length") != strconv.Itoa(len(base.Expect.Ask.Won)) {
						t.Fatalf("edge answer: %d %v %q", resp.StatusCode, resp.Header, body)
					}
					if len(h.pyRequests()) != 0 {
						t.Fatalf("answered request still reached python")
					}
					sCalls, dCalls := h.admitter.counts()
					if sCalls != 1 || dCalls != 0 {
						t.Fatalf("admitter calls settles=%d disp=%d", sCalls, dCalls)
					}
					ended := h.assertPairs(t)
					if ended[0]["end"] != "answered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
						t.Fatalf("ended=%+v", ended[0])
					}
					h.edge.settles.flush(false)
					lines := parsedLines(t, h.logs)
					if len(lines) != 1 || lines[0].Counts["arrived"] != 1 || lines[0].Counts["answered"] != 1 ||
						lines[0].ByName["ends"]["answered"] != 1 {
						t.Fatalf("counts=%+v", lines)
					}
				})
			})
		}
	})

	t.Run("every non-winning SettleByOwner passes to python with no comparison", func(t *testing.T) {
		goodDigest, _ := hex.DecodeString(base.Expect.Ask.FullSHA256)
		badDigest := bytes.Repeat([]byte{0x11}, sha256.Size)
		for _, tc := range []struct {
			name    string
			ans     frontdoor.TerminalAnswer
			cause   string
			wantEnd string
		}{
			{"past_cutoff", frontdoor.TerminalAnswer{Status: frontdoor.Failed}, "past_cutoff", "asked.past_cutoff"},
			{"unreachable", frontdoor.TerminalAnswer{Status: frontdoor.Failed}, "UNREACHABLE", "asked.unreachable"},
			{"budget", frontdoor.TerminalAnswer{Status: frontdoor.Failed}, "budget", "asked.budget"},
			{"failed", frontdoor.TerminalAnswer{Status: frontdoor.Failed}, "", "asked.failed"},
			{"failed same charge", frontdoor.TerminalAnswer{Status: frontdoor.Failed, Kind: record.Settle, Charge: base.Expect.Ask.Charge, Digest: goodDigest}, "", "asked.failed"},
			{"invalid", frontdoor.TerminalAnswer{Status: frontdoor.Invalid}, "", "asked.invalid"},
			{"recorded", frontdoor.TerminalAnswer{Status: frontdoor.Recorded}, "", "asked.recorded"},
			{"won refund", frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Refund, Charge: 0, Digest: goodDigest}, "", "asked.won"},
			{"won refund same charge", frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Refund, Charge: base.Expect.Ask.Charge, Digest: goodDigest}, "", "asked.won"},
			{"won wrong charge", frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Settle, Charge: base.Expect.Ask.Charge + 1, Digest: goodDigest}, "", "asked.won"},
			{"won missing digest", frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Settle, Charge: base.Expect.Ask.Charge}, "", "asked.won"},
			{"won wrong digest", frontdoor.TerminalAnswer{Status: frontdoor.Won, Kind: record.Settle, Charge: base.Expect.Ask.Charge, Digest: badDigest}, "", "asked.won"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, answerAll, nil)
					h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
						return tc.ans, tc.cause
					}
					// Python returns a different 200 duplicate to prove nothing is compared.
					otherWon := strings.Replace(base.Expect.Ask.Won, `"cost_microdollars":200`, `"cost_microdollars":999`, 1)
					h.setPython(func(w http.ResponseWriter, r *http.Request) {
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(otherWon))
					})
					resp, body := h.post(t, base.Body, nil)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != otherWon {
						t.Fatalf("python answer not passed: %d %q", resp.StatusCode, body)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("expected python handoff, got %d", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)
					ended := h.assertPairs(t)
					if ended[0]["end"] != tc.wantEnd {
						t.Fatalf("ended=%+v want %q", ended[0], tc.wantEnd)
					}
					if _, dCalls := h.admitter.counts(); dCalls != 0 {
						t.Fatalf("unexpected disposition call %d", dCalls)
					}
					if diffs := h.linesWith(settleDiffPrefix); len(diffs) != 0 {
						t.Fatalf("unexpected differs: %v", diffs)
					}
					h.edge.settles.flush(false)
					lines := parsedLines(t, h.logs)
					_, reason, _ := strings.Cut(tc.wantEnd, ".")
					if lines[0].Counts["answered"] != 0 || lines[0].ByName["ends"]["asked"] != 1 ||
						lines[0].ByName["reasons"][reason] != 1 {
						t.Fatalf("counts=%+v", lines[0])
					}
				})
			})
		}
	})

	t.Run("pre-ask exits in answering mode pass with no comparison", func(t *testing.T) {
		for _, tc := range []struct {
			name    string
			setup   func(*testing.T, *settleHarness)
			wantEnd string
		}{
			{"not_taken", func(t *testing.T, h *settleHarness) {
				pol := buildSettlePolicy(t, base.Now, base.Rules, func(p *routingsnapshot.EdgePolicy) {
					answerAll(p)
					ws := []string{"other-ws"}
					p.AsyncSettle.AdmissionWorkspaces = &ws
				})
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			}, "passed.not_taken"},
			{"no_row", func(t *testing.T, h *settleHarness) { delete(h.rows.by, base.Row.AuthorizationID) }, "passed.no_row"},
			{"row_unread", func(t *testing.T, h *settleHarness) {
				h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
					return store.SettleRow{}, false, errors.New("db down")
				}
			}, "failed.row_unread"},
			{"row_unread timeout", func(t *testing.T, h *settleHarness) {
				h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
					<-ctx.Done()
					return store.SettleRow{}, false, ctx.Err()
				}
			}, "failed.row_unread"},
			{"not_marked", func(t *testing.T, h *settleHarness) {
				unmarked := settleVectorNamed(t, "refuse_unmarked_row")
				r := unmarked.Row.toSettleRow(t)
				r.AuthorizationID = base.Row.AuthorizationID
				h.rows.by[base.Row.AuthorizationID] = r
			}, "passed.not_marked"},
			{"settled", func(t *testing.T, h *settleHarness) {
				settled := settleVectorNamed(t, "refuse_settled_normal")
				r := settled.Row.toSettleRow(t)
				r.AuthorizationID = base.Row.AuthorizationID
				h.rows.by[base.Row.AuthorizationID] = r
			}, "passed.settled"},
			{"no_snapshot", func(t *testing.T, h *settleHarness) { h.edge.poller.current.Store(nil) }, "failed.no_snapshot"},
			{"no_provider_name", func(t *testing.T, h *settleHarness) {
				snap := buildSettleSnapshot(t, base.Now, "", "", "", "", nil)
				h.edge.poller.current.Store(hold(snap, routingsnapshot.Claims{CompiledAt: snap.CompiledAt, NotAfter: snap.NotAfter, SHA256: "s"}))
			}, "passed.no_provider_name"},
			{"no_admitter", func(t *testing.T, h *settleHarness) { h.holder.Bind(nil) }, "failed.no_admitter"},
			{"panic in row read", func(t *testing.T, h *settleHarness) {
				h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) { panic("boom") }
			}, "failed.panic"},
			{"panic in SettleByOwner", func(t *testing.T, h *settleHarness) {
				h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) { panic("boom") }
			}, "failed.panic"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					h := newSettleHarness(t, base, nil, answerAll, nil)
					tc.setup(t, h)
					// Python returns FINISHED to confirm answering mode does not compare (no gap.*).
					resp, body := h.post(t, base.Body, nil)
					h.waitInflight()
					if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
						t.Fatalf("python answer: %d %q", resp.StatusCode, body)
					}
					reqs := h.pyRequests()
					if len(reqs) != 1 {
						t.Fatalf("expected python handoff, got %d", len(reqs))
					}
					h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)
					ended := h.assertPairs(t)
					if ended[0]["end"] != tc.wantEnd {
						t.Fatalf("ended=%+v want %q", ended[0], tc.wantEnd)
					}
				})
			})
		}
	})

	t.Run("answering uses request context so leaving caller stops work", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, answerAll, nil)
			entered := make(chan struct{})
			canceled := make(chan error, 1)
			h.admitter.settleFn = func(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				close(entered)
				<-ctx.Done()
				canceled <- ctx.Err()
				return frontdoor.TerminalAnswer{Status: frontdoor.Failed}, "unreachable"
			}
			ctx, cancel := context.WithCancel(context.Background())
			req, _ := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			done := make(chan struct{})
			go func() {
				resp, _ := h.client.Do(req)
				if resp != nil {
					_ = resp.Body.Close()
				}
				close(done)
			}()
			<-entered
			cancel()
			if err := <-canceled; !errors.Is(err, context.Canceled) {
				t.Fatalf("SettleByOwner context err=%v", err)
			}
			<-done
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "asked.unreachable" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("caller leaves while the row is read ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, answerAll, nil)
			reading := make(chan struct{})
			read := make(chan error, 1)
			h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
				close(reading)
				<-ctx.Done()
				read <- ctx.Err()
				return store.SettleRow{}, false, ctx.Err()
			}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			req, _ := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			done := make(chan struct{})
			go func() {
				defer close(done)
				resp, _ := h.client.Do(req)
				if resp != nil {
					_ = resp.Body.Close()
				}
			}()
			<-reading
			cancel()
			// Canceled, and not the read's own deadline.
			if err := <-read; !errors.Is(err, context.Canceled) {
				t.Fatalf("the read's context: %v", err)
			}
			<-done
			h.waitInflight()
			if settles, _ := h.admitter.counts(); settles != 0 {
				t.Fatalf("the owner was asked %d times", settles)
			}
			ended := h.assertPairs(t)
			if len(ended) != 1 || ended[0]["end"] != "unanswered" ||
				ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v", ended)
			}
		})
	})

	t.Run("non-answering workspace is still compared when another workspace answers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			otherOnly := func(p *routingsnapshot.EdgePolicy) {
				ws := []string{"ws-other-answering"}
				p.FastpathEdgeSettles.AnswerWorkspaces = &ws
			}
			h := newSettleHarness(t, base, nil, otherOnly, nil)
			resp, body := h.post(t, base.Body, nil)
			h.waitInflight()
			if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
				t.Fatalf("response: %d %q", resp.StatusCode, body)
			}
			reqs := h.pyRequests()
			if len(reqs) != 1 {
				t.Fatalf("expected python call, got %d", len(reqs))
			}
			h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)
			if sCalls, dCalls := h.admitter.counts(); sCalls != 0 || dCalls != 1 {
				t.Fatalf("calls settles=%d disp=%d, want 0 and 1", sCalls, dCalls)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "same" {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	t.Run("answering busy when AtOnce is full passes to python", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, func(cfg *Config) {
				cfg.Settles.AtOnce = 1
			}, answerAll, nil)
			entered := make(chan struct{})
			release := make(chan struct{})
			releaseOwner := sync.OnceFunc(func() { close(release) })
			defer releaseOwner()
			h.admitter.settleFn = func(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				close(entered)
				<-release
				digest, _ := hex.DecodeString(base.Expect.Ask.FullSHA256)
				return frontdoor.TerminalAnswer{
					Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: digest,
				}, ""
			}
			firstDone := make(chan postResult, 1)
			go func() {
				firstDone <- h.tryPost(base.Body, nil)
			}()
			awaitSignal(t, entered, firstDone, "the owner was asked")
			// Second request cannot acquire a slot and passes straight to Python.
			resp, body := h.post(t, base.Body, nil)
			if resp.StatusCode != http.StatusOK || string(body) != base.Expect.Ask.Won {
				t.Fatalf("busy response: %d %q", resp.StatusCode, body)
			}
			reqs := h.pyRequests()
			if len(reqs) != 1 {
				t.Fatalf("expected busy request to pass to python, got %d", len(reqs))
			}
			h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", base.Body, settlePostHeaders(nil), Absent)
			releaseOwner()
			if res := <-firstDone; res.err != nil {
				t.Fatalf("first post failed: %v", res.err)
			} else if res.resp.StatusCode != http.StatusOK || string(res.body) != base.Expect.Ask.Won {
				t.Fatalf("first response: %d %q", res.resp.StatusCode, res.body)
			}
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "answered" || ended[1]["end"] != "failed.busy" {
				t.Fatalf("ended=%+v", ended)
			}
		})
	})
}

// settleIDs names so many authorizations of step 11's hundredth, and so many
// that are not of it.
func settleIDs(t *testing.T, prefix string, held, others int) (heldIDs, otherIDs []string) {
	t.Helper()
	for i := range 100_000 {
		id := fmt.Sprintf("%s-%d", prefix, i)
		if marks.HeldBack(id, marks.StepAnswers) {
			heldIDs = append(heldIDs, id)
		} else {
			otherIDs = append(otherIDs, id)
		}
		if len(heldIDs) >= held && len(otherIDs) >= others {
			return heldIDs[:held], otherIDs[:others]
		}
	}
	t.Fatalf("of 100,000 ids %d are of the hundredth and %d are not", len(heldIDs), len(otherIDs))
	return nil, nil
}

func TestSettleHeldBackHundredthIsCompared(t *testing.T) {
	held, others := settleIDs(t, "gwa-edge-step11", 1, 1)
	heldID, normalID := held[0], others[0]
	now := int64(1791979200)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	heldCase := mintSettleRequest(t, pub, priv, heldID, "ws-vec-1", now)
	normalCase := mintSettleRequest(t, pub, priv, normalID, "ws-vec-1", now)

	bubble.Test(t, func(t *testing.T) {
		answerWS := func(p *routingsnapshot.EdgePolicy) {
			ws := []string{"ws-vec-1"}
			p.FastpathEdgeSettles.AnswerWorkspaces = &ws
		}
		h := newSettleHarness(t, heldCase, nil, answerWS, nil)
		h.rows.by[normalCase.Row.AuthorizationID] = normalCase.Row.toSettleRow(t)
		normalDigest, _ := hex.DecodeString(normalCase.Expect.Ask.FullSHA256)
		heldDigest, _ := hex.DecodeString(heldCase.Expect.Ask.FullSHA256)

		h.admitter.settleFn = func(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
			return frontdoor.TerminalAnswer{
				Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: normalDigest,
			}, ""
		}
		h.admitter.dispFn = func(ctx context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: heldDigest,
			}
		}

		// Held-back authorization passes to Python and is compared, never SettleByOwner.
		resp, body := h.post(t, heldCase.Body, nil)
		h.waitInflight()
		if resp.StatusCode != http.StatusOK || string(body) != heldCase.Expect.Ask.Won {
			t.Fatalf("held-back response: %d %q", resp.StatusCode, body)
		}
		reqs := h.pyRequests()
		if len(reqs) != 1 {
			t.Fatalf("held-back did not pass to python: %d", len(reqs))
		}
		h.assertHandoff(t, reqs[0], http.MethodPost, settlePath, "", heldCase.Body, settlePostHeaders(nil), Absent)
		if sCalls, dCalls := h.admitter.counts(); sCalls != 0 || dCalls != 1 {
			t.Fatalf("held-back calls settles=%d disp=%d, want 0 and 1", sCalls, dCalls)
		}

		// Normal authorization is answered by the edge and does not reach Python.
		resp, body = h.post(t, normalCase.Body, nil)
		h.waitInflight()
		if resp.StatusCode != http.StatusOK || string(body) != normalCase.Expect.Ask.Won {
			t.Fatalf("normal response: %d %q", resp.StatusCode, body)
		}
		if len(h.pyRequests()) != 1 {
			t.Fatalf("normal request reached python: %d", len(h.pyRequests()))
		}
		if sCalls, dCalls := h.admitter.counts(); sCalls != 1 || dCalls != 1 {
			t.Fatalf("after normal calls settles=%d disp=%d, want 1 and 1", sCalls, dCalls)
		}

		ended := h.assertPairs(t)
		if ended[0]["authorization_id"] != heldID || ended[0]["end"] != "same" ||
			ended[1]["authorization_id"] != normalID || ended[1]["end"] != "answered" {
			t.Fatalf("ended=%+v", ended)
		}
	})
}

func TestSettleReadsPolicyAndSnapshotOnceAndReadsRowBeforePythonAnswers(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		rowEntered := make(chan struct{})
		rowRelease := make(chan struct{})
		releaseRow := sync.OnceFunc(func() { close(rowRelease) })
		defer releaseRow()
		rowDone := make(chan struct{})
		h.rows.hook = func(ctx context.Context, id string) (store.SettleRow, bool, error) {
			close(rowEntered)
			<-rowRelease
			row := base.Row.toSettleRow(t)
			close(rowDone)
			return row, true, nil
		}
		// Python waits until the row read has already completed (proving the row
		// is read as the request arrives and not after Python answers).
		h.setPython(func(w http.ResponseWriter, r *http.Request) {
			<-rowDone
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(base.Expect.Ask.Won))
		})

		done := make(chan postResult, 1)
		go func() {
			done <- h.tryPost(base.Body, nil)
		}()

		awaitSignal(t, rowEntered, done, "the row was read")
		// Clear both policy and snapshot mid-request; the in-flight request must
		// keep using the copies it read at arrival.
		h.edge.policy.current.Store(nil)
		h.edge.poller.current.Store(nil)
		releaseRow()

		if res := <-done; res.err != nil {
			t.Fatalf("post failed: %v", res.err)
		} else if res.resp.StatusCode != http.StatusOK || string(res.body) != base.Expect.Ask.Won {
			t.Fatalf("response: %d %q", res.resp.StatusCode, res.body)
		}
		h.waitInflight()
		ended := h.assertPairs(t)
		if ended[0]["end"] != "same" {
			t.Fatalf("mid-request policy/snapshot change broke request: %+v", ended[0])
		}
	})

	t.Run("answering mode keeps arrival policy and snapshot", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerWS := func(p *routingsnapshot.EdgePolicy) {
				ws := []string{base.Settle.WorkspaceID}
				p.FastpathEdgeSettles.AnswerWorkspaces = &ws
			}
			h := newSettleHarness(t, base, nil, answerWS, nil)
			rowEntered := make(chan struct{})
			rowRelease := make(chan struct{})
			releaseRow := sync.OnceFunc(func() { close(rowRelease) })
			defer releaseRow()
			h.rows.hook = func(ctx context.Context, id string) (store.SettleRow, bool, error) {
				close(rowEntered)
				<-rowRelease
				return base.Row.toSettleRow(t), true, nil
			}
			done := make(chan postResult, 1)
			go func() {
				done <- h.tryPost(base.Body, nil)
			}()
			awaitSignal(t, rowEntered, done, "the row was read")
			h.edge.policy.current.Store(nil)
			h.edge.poller.current.Store(nil)
			releaseRow()
			if res := <-done; res.err != nil {
				t.Fatalf("post failed: %v", res.err)
			} else if res.resp.StatusCode != http.StatusOK || string(res.body) != base.Expect.Ask.Won {
				t.Fatalf("response: %d %q", res.resp.StatusCode, res.body)
			}
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "answered" {
				t.Fatalf("mid-request policy/snapshot change broke answering: %+v", ended[0])
			}
		})
	})
}

// TestSettleStopOrderPeriodicRetryAndNoTotalsAfterLast: canceling settles.run
// during a periodic record lookup returns the pending difference to the queue
// without writing a stale totals line, WaitSettles drains it before last=1,
// and no totals line is written after last=1.
func TestSettleStopOrderPeriodicRetryAndNoTotalsAfterLast(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		row, _, ourFull, _ := withSealedEnvelope(t, base, "lease-stop-order")
		otherFull := strings.Replace(string(ourFull), `"shard":16`, `"shard":9`, 1)
		otherSum := sha256.Sum256([]byte(otherFull))
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.ShadowEvery = time.Minute
			cfg.Settles.ReadWithin = 5 * time.Second
		}, nil, nil)
		h.rows.by[row.AuthorizationID] = row
		h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled",
				Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
			}
		}

		h.post(t, base.Body, nil)
		h.waitInflight()
		if len(h.linesWith(settleMembersPrefix)) != 0 {
			t.Fatalf("logged diff before periodic retry")
		}

		// Pause the periodic lookup on its context so shutdown interrupts it.
		entered := make(chan struct{})
		var once sync.Once
		h.records.mu.Lock()
		h.records.stagedHook = func(ctx context.Context, _ string, _ []byte) (store.StagedRecord, bool, error) {
			once.Do(func() { close(entered) })
			<-ctx.Done()
			return store.StagedRecord{}, false, ctx.Err()
		}
		h.records.mu.Unlock()

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			h.edge.settles.run(runCtx)
			close(runDone)
		}()
		time.Sleep(time.Minute)
		<-entered

		// Stop the minute worker while it holds the diff off the queue.
		// The periodic tick wrote its last=0 line before starting the lookup,
		// and canceling it writes neither a second totals line nor an early diff.
		cancelRun()
		<-runDone
		if got := h.linesWith(settlesTotalPrefix); len(got) != 1 || logFields(got[0])["last"] != "0" {
			t.Fatalf("totals before WaitSettles=%v, want one last=0 line", got)
		}
		if got := h.linesWith(settleMembersPrefix); len(got) != 0 {
			t.Fatalf("canceled periodic tick logged diff early: %v", got)
		}

		// Final drain finds the record returned to the queue and writes last=1.
		h.records.mu.Lock()
		h.records.stagedHook = nil
		h.records.mu.Unlock()
		h.records.putStaged("lease-stop-order", otherSum[:], []byte(otherFull))
		h.edge.WaitSettles(context.Background())

		diffs := h.linesWith(settleMembersPrefix)
		if len(diffs) != 1 || logFields(diffs[0])["members"] != "activity.shard" {
			t.Fatalf("final drain diffs=%v", diffs)
		}
		totalsBefore := h.linesWith(settlesTotalPrefix)
		if len(totalsBefore) != 2 || logFields(totalsBefore[0])["last"] != "0" || logFields(totalsBefore[1])["last"] != "1" {
			t.Fatalf("totals lines=%v, want [last=0, last=1]", totalsBefore)
		}

		// Any flush attempted after last=1 writes nothing.
		h.edge.settles.flush(false)
		h.edge.settles.flush(true)
		if totalsAfter := h.linesWith(settlesTotalPrefix); len(totalsAfter) != 2 {
			t.Fatalf("totals written after last=1: %v", totalsAfter)
		}
	})
}

// TestSettleNoRulesCountedInTotalsWithoutReadingBody: when the policy carries
// no settle rules (or before the first good policy poll), async-v1 settles are
// counted in the cumulative totals as arrived and passed.no_rules, and the
// request streams to Python without buffering its body.
func TestSettleNoRulesCountedInTotalsWithoutReadingBody(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, nil, nil, nil)
		noRulesPol := buildSettlePolicy(t, base.Now, base.Rules, func(p *routingsnapshot.EdgePolicy) {
			p.FastpathEdgeSettles = nil
		})

		cases := []struct {
			name   string
			policy *heldPolicy
		}{
			{"policy without settle rules", &heldPolicy{
				policy: noRulesPol,
				claims: routingsnapshot.PolicyClaims{IssuedAt: noRulesPol.IssuedAt, NotAfter: noRulesPol.NotAfter, SHA256: "nr"},
			}},
			{"before first policy poll", nil},
		}

		for _, tc := range cases {
			h.edge.policy.current.Store(tc.policy)
			gotFirst := make(chan struct{})
			h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
				buf := make([]byte, len("part-one:"))
				if _, err := io.ReadFull(r.Body, buf); err != nil {
					t.Errorf("%s: python read first chunk: %v", tc.name, err)
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				close(gotFirst)
				rest, err := io.ReadAll(r.Body)
				if err != nil || string(buf)+string(rest) != "part-one:part-two" {
					t.Errorf("%s: python saw %q+%q err=%v", tc.name, buf, rest, err)
				}
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			})

			pr, pw := io.Pipe()
			defer pw.Close()
			req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
			if err != nil {
				t.Fatal(err)
			}
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")

			respDone := make(chan postResult, 1)
			go func() {
				respDone <- h.doRequest(req)
			}()

			if _, err := pw.Write([]byte("part-one:")); err != nil {
				t.Fatal(err)
			}
			// Python must receive part-one before part-two is written, proving
			// the edge did not read the body.
			awaitSignal(t, gotFirst, respDone, tc.name+": Python got the first chunk")
			if _, err := pw.Write([]byte("part-two")); err != nil {
				t.Fatal(err)
			}
			_ = pw.Close()

			res := <-respDone
			if res.err != nil || res.resp.StatusCode != http.StatusOK {
				t.Fatalf("%s: err=%v resp=%v body=%q", tc.name, res.err, res.resp, res.body)
			}
		}

		h.waitInflight()
		ended := h.assertPairs(t)
		if len(ended) != 2 || ended[0]["end"] != "passed.no_rules" || ended[1]["end"] != "passed.no_rules" {
			t.Fatalf("ended=%+v", ended)
		}
		h.edge.settles.flush(false)
		totals := logFields(h.linesWith(settlesTotalPrefix)[0])
		if totals["totals"] != `{"arrived":2,"passed.no_rules":2}` {
			t.Fatalf("totals=%v, want arrived=2 passed.no_rules=2", totals)
		}
		if apart := h.linesWith("fastpath.settle_apart "); len(apart) != 0 {
			t.Fatalf("passed.no_rules should not log settle_apart: %v", apart)
		}
	})
}

// TestSettleConflict409DistinguishesAmountMismatchFromLost: only Python's
// competing-terminal 409 counts as lost; an amount-mismatch 409 and any other
// 409 count as differs with a difference line.
func TestSettleConflict409DistinguishesAmountMismatchFromLost(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	amountMismatch := `{"error":{"claimed_cost_microdollars":200,"code":409,"expected_cost_microdollars":201,"message":"Async settlement amount mismatch","source":"router","type":"conflict"}}`
	abandoned := `{"error":{"code":409,"message":"Settlement intent has been abandoned","source":"router","type":"conflict"}}`
	extraField := `{"error":{"code":409,"extra":1,"message":"Settlement intent already exists with a different payload","source":"router","type":"conflict"}}`
	wrongType := `{"error":{"code":409,"message":"Settlement intent already exists with a different payload","source":"router","type":"bad_request"}}`

	for _, tc := range []struct {
		name     string
		body     string
		wantEnd  string
		wantWhat string
	}{
		{"competing terminal is lost", competingConflict409, "lost", ""},
		{"amount mismatch is differs", amountMismatch, "differs", "charge"},
		{"abandoned intent 409 is differs", abandoned, "differs", "refused"},
		{"minimal error 409 is differs", `{"error":{"code":409}}`, "differs", "refused"},
		{"empty body 409 is differs", "", "differs", "refused"},
		{"non-json 409 is differs", "conflict", "differs", "refused"},
		{"competing message with extra field is differs", extraField, "differs", "refused"},
		{"competing message with wrong type is differs", wrongType, "differs", "refused"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newSettleHarness(t, base, nil, nil, nil)
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusConflict)
					_, _ = w.Write([]byte(tc.body))
				})
				h.post(t, base.Body, nil)
				h.waitInflight()
				ended := h.assertPairs(t)
				if ended[0]["end"] != tc.wantEnd {
					t.Fatalf("ended=%+v, want %q", ended, tc.wantEnd)
				}
				diffs := h.linesWith(settleDiffPrefix)
				if tc.wantWhat == "" {
					if len(diffs) != 0 {
						t.Fatalf("unexpected diffs: %v", diffs)
					}
					return
				}
				if len(diffs) != 1 {
					t.Fatalf("diffs=%v, want 1", diffs)
				}
				f := logFields(diffs[0])
				if f["authorization_id"] != base.Settle.AuthorizationID || f["what"] != tc.wantWhat ||
					f["python"] != "409" || f["members"] != "-" {
					t.Fatalf("diff fields=%+v", f)
				}
				if strings.Contains(diffs[0], "201") {
					t.Fatalf("diff line leaked expected cost: %s", diffs[0])
				}
			})
		})
	}
}

// TestWaitSettlesBoundsFinalPendingDiffDrain: WaitSettles bounds the whole
// final retry of pending differences by its context and logs every still-unread
// difference with members=unread before writing last=1.
func TestWaitSettlesBoundsFinalPendingDiffDrain(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		row, _, ourFull, _ := withSealedEnvelope(t, base, "lease-bound-drain")
		otherFull := strings.Replace(string(ourFull), `"shard":16`, `"shard":9`, 1)
		otherSum := sha256.Sum256([]byte(otherFull))
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.Settles.ReadWithin = time.Second
		}, nil, nil)
		h.rows.by[row.AuthorizationID] = row
		h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled",
				Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
			}
		}

		// Queue all 16 pending differences (initial lookups miss immediately).
		for range maxPendingRecordDiffs {
			h.post(t, base.Body, nil)
		}
		h.waitInflight()
		if len(h.linesWith(settleMembersPrefix)) != 0 {
			t.Fatalf("expected 16 pending diffs, got early logs: %v", h.linesWith(settleMembersPrefix))
		}

		// During the final drain, the first lookup resolves quickly and every
		// later lookup stalls until its context expires.
		var drainCalls atomic.Int32
		h.records.mu.Lock()
		h.records.stagedHook = func(ctx context.Context, _ string, _ []byte) (store.StagedRecord, bool, error) {
			if drainCalls.Add(1) == 1 {
				return store.StagedRecord{AuthorizationID: "lease-bound-drain", Digest: otherSum[:], Body: []byte(otherFull)}, true, nil
			}
			<-ctx.Done()
			return store.StagedRecord{}, false, ctx.Err()
		}
		h.records.recordsHook = func(ctx context.Context, _ []string) (map[string]store.LeaseRecord, error) {
			<-ctx.Done()
			return nil, ctx.Err()
		}
		h.records.mu.Unlock()

		began := time.Now()
		drainCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		h.edge.WaitSettles(drainCtx)
		elapsed := time.Since(began)

		if elapsed != 3*time.Second {
			t.Fatalf("final drain took %v, want 3s bound", elapsed)
		}
		diffs := h.linesWith(settleMembersPrefix)
		if len(diffs) != maxPendingRecordDiffs {
			t.Fatalf("got %d diff lines, want %d", len(diffs), maxPendingRecordDiffs)
		}
		var resolved, unread int
		for _, line := range diffs {
			switch logFields(line)["members"] {
			case "activity.shard":
				resolved++
			case "unread":
				unread++
			default:
				t.Fatalf("unexpected diff line: %s", line)
			}
		}
		if resolved != 1 || unread != maxPendingRecordDiffs-1 {
			t.Fatalf("resolved=%d unread=%d, want 1 and %d", resolved, unread, maxPendingRecordDiffs-1)
		}
		totals := h.linesWith(settlesTotalPrefix)
		if len(totals) != 1 || logFields(totals[0])["last"] != "1" ||
			logFields(totals[0])["totals"] != `{"arrived":16,"differs":16}` {
			t.Fatalf("totals=%v", totals)
		}
	})
}

// TestSettleBusyPassesUnbufferedWithoutLoggingBeforePython: when every
// comparison slot is taken, the edge passes the settle to Python unbuffered
// without reading its body and does not log failed.busy before Python gets it.
func TestSettleBusyPassesUnbufferedWithoutLoggingBeforePython(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.Settles.AtOnce = 1
			cfg.Settles.ReadWithin = 10 * time.Second
		}, nil, nil)
		slotTaken := make(chan struct{})
		releaseSlot := make(chan struct{})
		unblockSlot := sync.OnceFunc(func() { close(releaseSlot) })
		defer func() {
			unblockSlot()
			h.waitInflight()
		}()
		h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
			close(slotTaken)
			<-releaseSlot
			return base.Row.toSettleRow(t), true, nil
		}

		// Occupy the single comparison slot.
		h.post(t, base.Body, nil)
		<-slotTaken

		gotFirst := make(chan struct{})
		var loggedBeforePython bool
		h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
			buf := make([]byte, len("chunk-1:"))
			if _, err := io.ReadFull(r.Body, buf); err != nil {
				t.Errorf("python read first chunk: %v", err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			loggedBeforePython = len(h.linesWith("fastpath.settle_apart ")) > 0
			close(gotFirst)
			rest, err := io.ReadAll(r.Body)
			if err != nil || string(buf)+string(rest) != "chunk-1:chunk-2" {
				t.Errorf("python body mismatch: %q+%q err=%v", buf, rest, err)
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		})

		pr, pw := io.Pipe()
		defer pw.Close()
		req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
		if err != nil {
			t.Fatal(err)
		}
		req.ContentLength = -1
		req.Header.Set(TokenHeader, token)
		req.Header.Set(settlementModeHeader, "async-v1")

		respDone := make(chan postResult, 1)
		go func() {
			respDone <- h.doRequest(req)
		}()

		if _, err := pw.Write([]byte("chunk-1:")); err != nil {
			t.Fatal(err)
		}
		// Python receives chunk-1 before chunk-2 is written, proving the edge
		// passed the request unbuffered without reading the body.
		awaitSignal(t, gotFirst, respDone, "Python got the first chunk")
		if loggedBeforePython {
			t.Fatal("failed.busy was logged before Python received the request")
		}
		if _, err := pw.Write([]byte("chunk-2")); err != nil {
			t.Fatal(err)
		}
		_ = pw.Close()

		res := <-respDone
		if res.err != nil || res.resp.StatusCode != http.StatusOK {
			t.Fatalf("busy response: err=%v resp=%v body=%q", res.err, res.resp, res.body)
		}

		// An oversized busy body also passes unbuffered as failed.busy, not failed.body.
		h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
			n, _ := io.Copy(io.Discard, r.Body)
			if n != maxBody+10 {
				t.Errorf("oversized busy body len=%d, want %d", n, maxBody+10)
			}
			w.WriteHeader(http.StatusOK)
		})
		h.post(t, strings.Repeat("b", maxBody+10), nil)

		unblockSlot()
		h.waitInflight()

		pairs := h.assertPairs(t)
		if len(pairs) != 3 || pairs[0]["end"] != "same" ||
			pairs[1]["end"] != "failed.busy" || pairs[2]["end"] != "failed.busy" {
			t.Fatalf("pairs=%+v", pairs)
		}
	})
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// TestSettleDiffLogsWithJournalErrorPriority: with default logging (Logf and
// LogDiff nil), fastpath.settle_differs is written directly with journald's
// <3> priority at byte 0 and no timestamp ahead of it, while ordinary lines
// keep log.Printf's format.
func TestSettleDiffLogsWithJournalErrorPriority(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	var out syncBuffer
	origOut := log.Writer()
	log.SetOutput(&out)
	t.Cleanup(func() { log.SetOutput(origOut) })

	bubble.Test(t, func(t *testing.T) {
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.Logf = nil
			cfg.Settles.LogDiff = nil
		}, nil, nil)
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"code":400}}`))
		})
		h.post(t, base.Body, nil)
		h.waitInflight()
		h.edge.settles.flush(true)

		wantDiff := "<3>fastpath.settle_differs authorization_id=" + base.Settle.AuthorizationID +
			" what=refused python=400 members=-"
		var sawDiff, sawTotals bool
		for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
			if line == wantDiff {
				sawDiff = true
			}
			if strings.Contains(line, settlesTotalPrefix) && !strings.HasPrefix(line, "<3>") {
				sawTotals = true
			}
		}
		if !sawDiff {
			t.Fatalf("missing exact <3> diff line %q in output:\n%s", wantDiff, out.String())
		}
		if !sawTotals {
			t.Fatalf("expected ordinary totals line without <3> in output:\n%s", out.String())
		}
	})
}

// TestSettleGapKeepsCheckedAuthorizationID: gap lines after a Read refusal
// keep a well-formed authorization id from Python's 200 duplicate answer, and
// fall back to "-" when the answer carries none or an ill-formed id.
func TestSettleGapKeepsCheckedAuthorizationID(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	dec := settleVectorNamed(t, "decide_non_stream")

	wonWithSID := func(sid string) string {
		return fmt.Sprintf(`{"data":{"acceptance":{"status":"duplicate","payload_hash":"h","settlement_status":"settled"},"trusted_router_settlement":{"v":1,"settlement_id":%q,"settlement_status":"settled","cost_microdollars":200}}}`, sid)
	}

	for _, tc := range []struct {
		name     string
		body     string
		pyBody   string
		setup    func(*testing.T, *settleHarness)
		wantEnd  string
		wantAuth string
	}{
		{
			name: "decide_off keeps valid id from python answer",
			body: dec.Body, pyBody: dec.Expect.Ask.Won,
			setup: func(t *testing.T, h *settleHarness) {
				pol := buildSettlePolicy(t, dec.Now, dec.Rules, func(p *routingsnapshot.EdgePolicy) {
					p.FastpathEdgeSettles.DecideRoute = nil
				})
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.decide_off", wantAuth: dec.Settle.AuthorizationID,
		},
		{
			name: "ticket_expired keeps valid id from python answer",
			body: base.Body, pyBody: base.Expect.Ask.Won,
			setup: func(t *testing.T, h *settleHarness) {
				h.clock.setUnix(base.Settle.Expires)
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.ticket_expired", wantAuth: base.Settle.AuthorizationID,
		},
		{
			name: "whitespace in settlement_id falls back to dash",
			body: base.Body, pyBody: wonWithSID("gwa bad\nid.settle"),
			setup: func(t *testing.T, h *settleHarness) {
				h.clock.setUnix(base.Settle.Expires)
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.ticket_expired", wantAuth: "-",
		},
		{
			name: "wrong suffix falls back to dash",
			body: base.Body, pyBody: wonWithSID("gwa-1.refund"),
			setup: func(t *testing.T, h *settleHarness) {
				h.clock.setUnix(base.Settle.Expires)
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.ticket_expired", wantAuth: "-",
		},
		{
			name: "overlong id falls back to dash",
			body: base.Body, pyBody: wonWithSID(strings.Repeat("a", 65) + ".settle"),
			setup: func(t *testing.T, h *settleHarness) {
				h.clock.setUnix(base.Settle.Expires)
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.ticket_expired", wantAuth: "-",
		},
		{
			name: "bare dash id falls back to dash",
			body: base.Body, pyBody: wonWithSID("-.settle"),
			setup: func(t *testing.T, h *settleHarness) {
				h.clock.setUnix(base.Settle.Expires)
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, nil)
				h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"}})
			},
			wantEnd: "gap.ticket_expired", wantAuth: "-",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newSettleHarness(t, base, nil, nil, nil)
				tc.setup(t, h)
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(tc.pyBody))
				})
				h.post(t, tc.body, nil)
				h.waitInflight()
				ended := h.assertPairs(t)
				if ended[0]["end"] != tc.wantEnd || ended[0]["authorization_id"] != tc.wantAuth {
					t.Fatalf("ended=%+v, want end=%q auth=%q", ended[0], tc.wantEnd, tc.wantAuth)
				}
			})
		})
	}
}

// TestSettleChecksTicketExpiryAfterBodyArrives: when headers arrive before a
// ticket's expiry and the last byte of the body arrives after it, both
// answering and comparison treat the ticket as expired as Python does.
func TestSettleChecksTicketExpiryAfterBodyArrives(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	if marks.HeldBack(base.Settle.AuthorizationID, marks.StepAnswers) {
		t.Fatalf("base vector %s happens to be held back", base.Settle.AuthorizationID)
	}
	syncExpired := `{"data":{"acceptance":{"status":"sync_required","payload_hash":null,"settlement_status":null},"reason":"ticket_expired"}}`

	for _, answering := range []bool{true, false} {
		name := "comparison"
		if answering {
			name = "answering"
		}
		t.Run(name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				var polMut func(*routingsnapshot.EdgePolicy)
				if answering {
					polMut = func(p *routingsnapshot.EdgePolicy) {
						ws := []string{base.Settle.WorkspaceID}
						p.FastpathEdgeSettles.AnswerWorkspaces = &ws
					}
				}
				h := newSettleHarness(t, base, nil, polMut, nil)
				// Policy stays live across the ticket's expiry.
				pol := buildSettlePolicy(t, base.Settle.Expires, base.Rules, polMut)
				h.edge.policy.current.Store(&heldPolicy{
					policy: pol,
					claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"},
				})
				// Headers arrive 100 ms before the ticket ends.
				h.clock.set(time.Unix(base.Settle.Expires-1, 900_000_000).UTC())

				var rowReads atomic.Int32
				h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
					rowReads.Add(1)
					return base.Row.toSettleRow(t), true, nil
				}
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(syncExpired))
				})

				pr, pw := io.Pipe()
				defer pw.Close()
				req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
				if err != nil {
					t.Fatal(err)
				}
				req.ContentLength = -1
				req.Header.Set(TokenHeader, token)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set(settlementModeHeader, "async-v1")

				type result struct {
					code int
					body string
				}
				done := make(chan result, 1)
				go func() {
					resp, err := h.client.Do(req)
					if err != nil {
						t.Errorf("client.Do: %v", err)
						done <- result{}
						return
					}
					b, _ := io.ReadAll(resp.Body)
					resp.Body.Close()
					done <- result{code: resp.StatusCode, body: string(b)}
				}()

				mid := len(base.Body) / 2
				if _, err := pw.Write([]byte(base.Body[:mid])); err != nil {
					t.Fatal(err)
				}
				// Wait until handleSettle has received the headers and is blocked
				// inside io.ReadAll waiting for the rest of the body.
				synctest.Wait()

				// Last byte arrives 100 ms after the ticket ended.
				h.clock.set(time.Unix(base.Settle.Expires, 100_000_000).UTC())
				if _, err := pw.Write([]byte(base.Body[mid:])); err != nil {
					t.Fatal(err)
				}
				_ = pw.Close()

				got := <-done
				h.waitInflight()

				if got.code != http.StatusOK || got.body != syncExpired {
					t.Fatalf("caller got %d %q, want Python sync_required(ticket_expired)", got.code, got.body)
				}
				if sCalls, dCalls := h.admitter.counts(); sCalls != 0 || dCalls != 0 {
					t.Fatalf("admitter calls settles=%d disp=%d, want 0 and 0", sCalls, dCalls)
				}
				if rowReads.Load() != 0 {
					t.Fatalf("row was read %d times for a ticket that expired in transit", rowReads.Load())
				}
				ended := h.assertPairs(t)
				if ended[0]["end"] != "passed.ticket_expired" {
					t.Fatalf("ended=%+v, want passed.ticket_expired", ended[0])
				}
			})
		})
	}
}

// TestSettleTotalsHeldBackCountsAnsweringCohortOnly: held_back on the totals
// line counts only the ends of settles whose workspace is in the answering
// cohort and whose authorization id is held back by StepAnswers, is taken
// under the same lock as totals and at_ms, and is {} when there is none. One
// that does not stream is Python's and compared whatever its id: the edge
// answers none, so it holds none back.
func TestSettleTotalsHeldBackCountsAnsweringCohortOnly(t *testing.T) {
	heldIDs, others := settleIDs(t, "gwa-hb-test", 4, 1)
	normalID := others[0]
	now := int64(1791979200)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	wsA, wsB := "ws-vec-1", "ws-vec-2"
	aNormal := mintSettleRequest(t, pub, priv, normalID, wsA, now)
	aHeldSame := mintSettleRequest(t, pub, priv, heldIDs[0], wsA, now)
	aHeldLost := mintSettleRequest(t, pub, priv, heldIDs[1], wsA, now)
	bHeldSame := mintSettleRequest(t, pub, priv, heldIDs[2], wsB, now)
	bNormal := mintSettleRequest(t, pub, priv, "gwa-b-normal", wsB, now)
	aNormalWhole := mintSettle(t, pub, priv, "gwa-a-whole", wsA, now, false)
	aHeldWhole := mintSettle(t, pub, priv, heldIDs[3], wsA, now, false)
	if marks.HeldBack(aNormalWhole.Settle.AuthorizationID, marks.StepAnswers) {
		t.Fatal("gwa-a-whole unexpectedly held back")
	}
	if marks.HeldBack(bNormal.Settle.AuthorizationID, marks.StepAnswers) {
		t.Fatal("gwa-b-normal unexpectedly held back")
	}

	bubble.Test(t, func(t *testing.T) {
		answerA := func(p *routingsnapshot.EdgePolicy) {
			ws := []string{wsA}
			p.FastpathEdgeSettles.AnswerWorkspaces = &ws
		}
		h := newSettleHarness(t, aNormal, nil, answerA, nil)
		allCases := []settleVectorCase{aNormal, aHeldSame, aHeldLost, bHeldSame, bNormal, aNormalWhole, aHeldWhole}
		digests := map[string][]byte{}
		wons := map[string]string{}
		for _, c := range allCases {
			h.rows.by[c.Row.AuthorizationID] = c.Row.toSettleRow(t)
			d, _ := hex.DecodeString(c.Expect.Ask.FullSHA256)
			digests[c.Expect.Ask.Row.Admission] = d
			wons[c.Settle.AuthorizationID] = c.Expect.Ask.Won
		}

		// Before any settle, held_back is {} and not_streaming is absent.
		h.edge.settles.flush(false)
		first := logFields(h.linesWith(settlesTotalPrefix)[0])
		if first["totals"] != "{}" || first["held_back"] != "{}" || first["not_streaming"] != "" {
			t.Fatalf("empty flush: %v", first)
		}

		h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
			return frontdoor.TerminalAnswer{
				Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: digests[s.Row.Admission],
			}, ""
		}
		h.admitter.dispFn = func(_ context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: digests[d.Row.Admission],
			}
		}

		// 1. Workspace A normal id: answered by edge, not held back.
		h.post(t, aNormal.Body, nil)
		// 2. Workspace A held-back id: compared, same.
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(wons[aHeldSame.Settle.AuthorizationID]))
		})
		h.post(t, aHeldSame.Body, nil)
		// 3. Workspace A held-back id: compared, competing 409 -> lost.
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(competingConflict409))
		})
		h.post(t, aHeldLost.Body, nil)
		// 4. Workspace B held-back id (outside answering cohort): compared, same, NOT in held_back.
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(wons[bHeldSame.Settle.AuthorizationID]))
		})
		h.post(t, bHeldSame.Body, nil)
		// 5. Workspace B normal id: compared, same, NOT in held_back.
		h.setPython(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(wons[bNormal.Settle.AuthorizationID]))
		})
		h.post(t, bNormal.Body, nil)
		// 6. Workspace A's two that do not stream: compared, same, NOT in held_back.
		for _, c := range []settleVectorCase{aNormalWhole, aHeldWhole} {
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(wons[c.Settle.AuthorizationID]))
			})
			h.post(t, c.Body, nil)
		}

		h.waitInflight()
		h.assertPairs(t)

		// Verify clock, totals and held_back are taken under s.mu on flush.
		var lockHeld bool
		h.edge.settles.clock = func() time.Time {
			free := h.edge.settles.mu.TryLock()
			if free {
				h.edge.settles.mu.Unlock()
			}
			lockHeld = !free
			return time.Unix(now, 0).UTC()
		}
		h.edge.WaitSettles(context.Background())

		lines := h.linesWith(settlesTotalPrefix)
		lastLine := lines[len(lines)-1]
		wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
			strconv.FormatInt(now*1000, 10) +
			` totals={"answered":1,"arrived":7,"lost":1,"same":5} held_back={"lost":1,"same":1} not_streaming={"same":2}`
		if !lockHeld || lastLine != wantLine {
			t.Fatalf("lockHeld=%v\ngot:  %s\nwant: %s", lockHeld, lastLine, wantLine)
		}
	})
}

// TestSettleChecksPolicyAndSnapshotExpiryAfterBodyArrives verifies that a
// policy or snapshot captured at arrival is judged against the clock read
// after the body arrives, on both the answering and comparison paths.
func TestSettleChecksPolicyAndSnapshotExpiryAfterBodyArrives(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	if marks.HeldBack(base.Settle.AuthorizationID, marks.StepAnswers) {
		t.Fatalf("base vector %s happens to be held back", base.Settle.AuthorizationID)
	}
	otherWon := strings.Replace(base.Expect.Ask.Won, `"cost_microdollars":200`, `"cost_microdollars":999`, 1)

	for _, object := range []string{"policy", "snapshot"} {
		for _, answering := range []bool{true, false} {
			mode := "comparison"
			if answering {
				mode = "answering"
			}
			t.Run(object+"/"+mode, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					var polMut func(*routingsnapshot.EdgePolicy)
					if answering {
						polMut = func(p *routingsnapshot.EdgePolicy) {
							ws := []string{base.Settle.WorkspaceID}
							p.FastpathEdgeSettles.AnswerWorkspaces = &ws
						}
					}
					h := newSettleHarness(t, base, nil, polMut, nil)

					var expiry int64
					var wantEnd, wantAuth string
					if object == "policy" {
						pol := buildSettlePolicy(t, base.Now, base.Rules, polMut)
						h.edge.policy.current.Store(&heldPolicy{
							policy: pol,
							claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"},
						})
						expiry = pol.NotAfter
						wantEnd = "passed.no_rules"
						wantAuth = "-"
					} else {
						// Build a snapshot whose not_after falls before the ticket expires,
						// while keeping the policy fresh past that boundary.
						snap := buildSettleSnapshot(t, base.Now-3500, base.Settle.Endpoint, base.Settle.Model, base.Settle.Provider, base.ProviderName, nil)
						h.edge.poller.current.Store(hold(snap, routingsnapshot.Claims{
							CompiledAt: snap.CompiledAt, NotAfter: snap.NotAfter, SHA256: "s",
						}))
						pol := buildSettlePolicy(t, snap.NotAfter, base.Rules, polMut)
						h.edge.policy.current.Store(&heldPolicy{
							policy: pol,
							claims: routingsnapshot.PolicyClaims{IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter, SHA256: "p"},
						})
						expiry = snap.NotAfter
						wantEnd = "failed.no_snapshot"
						wantAuth = base.Settle.AuthorizationID
					}
					if expiry >= base.Settle.Expires {
						t.Fatalf("expiry %d must precede ticket expiry %d", expiry, base.Settle.Expires)
					}

					// Headers arrive 100 ms before the captured object expires.
					h.clock.set(time.Unix(expiry-1, 900_000_000).UTC())

					var rowReads atomic.Int32
					h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
						rowReads.Add(1)
						return base.Row.toSettleRow(t), true, nil
					}

					mid := len(base.Body) / 2
					gotFirst := make(chan struct{})
					if answering {
						h.setPython(func(w http.ResponseWriter, _ *http.Request) {
							w.Header().Set("Content-Type", "application/json")
							w.WriteHeader(http.StatusOK)
							_, _ = w.Write([]byte(otherWon))
						})
					} else {
						h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
							buf := make([]byte, mid)
							if _, err := io.ReadFull(r.Body, buf); err != nil {
								w.WriteHeader(http.StatusInternalServerError)
								return
							}
							close(gotFirst)
							rest, err := io.ReadAll(r.Body)
							if err != nil || string(buf)+string(rest) != base.Body {
								w.WriteHeader(http.StatusInternalServerError)
								return
							}
							w.Header().Set("Content-Type", "application/json")
							w.WriteHeader(http.StatusOK)
							_, _ = w.Write([]byte(otherWon))
						})
					}

					pr, pw := io.Pipe()
					defer pw.Close()
					req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
					if err != nil {
						t.Fatal(err)
					}
					req.ContentLength = -1
					req.Header.Set(TokenHeader, token)
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set(settlementModeHeader, "async-v1")

					done := make(chan postResult, 1)
					go func() {
						done <- h.doRequest(req)
					}()

					if _, err := pw.Write([]byte(base.Body[:mid])); err != nil {
						t.Fatal(err)
					}
					if answering {
						synctest.Wait()
					} else {
						awaitSignal(t, gotFirst, done, "Python got the first chunk")
					}

					// Last body byte arrives 100 ms after expiry.
					h.clock.set(time.Unix(expiry, 100_000_000).UTC())
					if _, err := pw.Write([]byte(base.Body[mid:])); err != nil {
						t.Fatal(err)
					}
					_ = pw.Close()

					res := <-done
					h.waitInflight()

					if res.err != nil {
						t.Fatalf("request failed: %v", res.err)
					}
					if res.resp.StatusCode != http.StatusOK || string(res.body) != otherWon {
						t.Fatalf("caller got %d %q, want Python answer %q", res.resp.StatusCode, res.body, otherWon)
					}
					if sCalls, dCalls := h.admitter.counts(); sCalls != 0 || dCalls != 0 {
						t.Fatalf("admitter calls settles=%d disp=%d, want 0 and 0", sCalls, dCalls)
					}
					if object == "policy" && rowReads.Load() != 0 {
						t.Fatalf("row was read %d times for expired policy", rowReads.Load())
					}
					if diffs := h.linesWith(settleDiffPrefix); len(diffs) != 0 {
						t.Fatalf("expired %s still compared: %v", object, diffs)
					}
					ended := h.assertPairs(t)
					if ended[0]["end"] != wantEnd || ended[0]["authorization_id"] != wantAuth {
						t.Fatalf("ended=%+v, want end=%q auth=%q", ended[0], wantEnd, wantAuth)
					}
				})
			})
		}
	}
}

// TestSettleSlotHeldUntilForwardFinishes verifies that AtOnce=1 keeps a slot
// occupied until the forward to Python finishes for chunked over-limit bodies,
// unmarked rows, and failed row reads, and that declared Content-Length over
// maxBody is never buffered and holds no slot.
func TestSettleSlotHeldUntilForwardFinishes(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	unmarkedRow := settleVectorNamed(t, "refuse_unmarked_row").Row.toSettleRow(t)
	unmarkedRow.AuthorizationID = base.Row.AuthorizationID

	for _, mode := range []string{"comparison", "answering_other_workspace", "answering_workspace"} {
		for _, kind := range []string{"chunked_over_limit", "unmarked_row", "row_read_failed"} {
			t.Run(mode+"/"+kind, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					var polMut func(*routingsnapshot.EdgePolicy)
					switch mode {
					case "answering_other_workspace":
						polMut = func(p *routingsnapshot.EdgePolicy) {
							ws := []string{"other-answering-ws"}
							p.FastpathEdgeSettles.AnswerWorkspaces = &ws
						}
					case "answering_workspace":
						polMut = func(p *routingsnapshot.EdgePolicy) {
							ws := []string{base.Settle.WorkspaceID}
							p.FastpathEdgeSettles.AnswerWorkspaces = &ws
						}
					}
					h := newSettleHarness(t, base, func(cfg *Config) {
						cfg.Settles.AtOnce = 1
					}, polMut, nil)

					var rowMode atomic.Int32
					switch kind {
					case "unmarked_row":
						rowMode.Store(1)
					case "row_read_failed":
						rowMode.Store(2)
					}
					h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
						switch rowMode.Load() {
						case 1:
							return unmarkedRow, true, nil
						case 2:
							return store.SettleRow{}, false, errors.New("spanner unavailable")
						default:
							return base.Row.toSettleRow(t), true, nil
						}
					}

					firstEnded := make(chan struct{})
					var firstEndOnce sync.Once
					prevEnded := h.edge.settles.ended
					h.edge.settles.ended = func(number int64, authID, end string) {
						prevEnded(number, authID, end)
						if number == 1 {
							firstEndOnce.Do(func() { close(firstEnded) })
						}
					}

					pyHeld := make(chan struct{})
					pyRelease := make(chan struct{})
					unblockPy := sync.OnceFunc(func() { close(pyRelease) })
					defer unblockPy()

					var pyCount atomic.Int32
					h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
						n := pyCount.Add(1)
						_, _ = io.Copy(io.Discard, r.Body)
						if n == 1 {
							close(pyHeld)
							<-pyRelease
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(base.Expect.Ask.Won))
					})

					firstDone := make(chan postResult, 1)
					if kind == "chunked_over_limit" {
						req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath,
							io.NopCloser(strings.NewReader(strings.Repeat("x", maxBody+5))))
						if err != nil {
							t.Fatal(err)
						}
						req.ContentLength = -1
						req.Header.Set(TokenHeader, token)
						req.Header.Set("Content-Type", "application/json")
						req.Header.Set(settlementModeHeader, "async-v1")
						go func() {
							firstDone <- h.doRequest(req)
						}()
					} else {
						go func() {
							firstDone <- h.tryPost(base.Body, nil)
						}()
					}

					awaitSignal(t, pyHeld, firstDone, "Python was held")
					if kind != "chunked_over_limit" && mode != "answering_workspace" {
						// Confirm the comparison finished and returned while the
						// forward to Python is still held.
						<-firstEnded
					}
					synctest.Wait()

					// A second settle must find no slot while request 1's forward is held.
					resp2, body2 := h.post(t, base.Body, nil)
					if resp2.StatusCode != http.StatusOK || string(body2) != base.Expect.Ask.Won {
						t.Fatalf("busy settle disturbed python: %d %q", resp2.StatusCode, body2)
					}
					synctest.Wait()
					h.pyMu.Lock()
					end2 := slices.Clone(h.ends[2])
					h.pyMu.Unlock()
					if len(end2) != 1 || end2[0]["end"] != "failed.busy" {
						t.Fatalf("second settle while forward held ended %+v, want failed.busy", end2)
					}

					// Let request 1 finish; the slot must become available again.
					unblockPy()
					res1 := <-firstDone
					if res1.err != nil {
						t.Fatalf("first request failed: %v", res1.err)
					}
					if res1.resp.StatusCode != http.StatusOK {
						t.Fatalf("first status %d, want 200", res1.resp.StatusCode)
					}
					h.waitInflight()
					synctest.Wait()

					rowMode.Store(0)
					resp3, body3 := h.post(t, base.Body, nil)
					h.waitInflight()
					if resp3.StatusCode != http.StatusOK || string(body3) != base.Expect.Ask.Won {
						t.Fatalf("third response: %d %q", resp3.StatusCode, body3)
					}

					pairs := h.assertPairs(t)
					wantFirst := map[string]string{
						"chunked_over_limit": "failed.body",
						"unmarked_row":       "passed.not_marked",
						"row_read_failed":    "failed.row_unread",
					}[kind]
					wantThird := "same"
					if mode == "answering_workspace" {
						wantThird = "answered"
					}
					if len(pairs) != 3 || pairs[0]["end"] != wantFirst ||
						pairs[1]["end"] != "failed.busy" || pairs[2]["end"] != wantThird {
						t.Fatalf("pairs=%+v", pairs)
					}
				})
			})
		}
	}

	t.Run("declared Content-Length over maxBody is never buffered and holds no slot", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, func(cfg *Config) {
				cfg.Settles.AtOnce = 1
			}, nil, nil)

			pyGotFirst := make(chan struct{})
			pyRelease := make(chan struct{})
			unblockPy := sync.OnceFunc(func() { close(pyRelease) })
			defer unblockPy()

			var pyCount atomic.Int32
			h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
				if pyCount.Add(1) == 1 {
					head := make([]byte, 16)
					if _, err := io.ReadFull(r.Body, head); err != nil {
						w.WriteHeader(http.StatusInternalServerError)
						return
					}
					close(pyGotFirst)
					<-pyRelease
					_, _ = io.Copy(io.Discard, r.Body)
					w.WriteHeader(http.StatusRequestEntityTooLarge)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(base.Expect.Ask.Won))
			})

			bigDone := make(chan postResult, 1)
			go func() {
				bigDone <- h.tryPost(strings.Repeat("x", maxBody+5), nil)
			}()
			awaitSignal(t, pyGotFirst, bigDone, "Python got the first bytes")

			// Request 2 must acquire the single slot and compare same while the
			// declared over-limit request is still streaming to upstream.
			resp2, body2 := h.post(t, base.Body, nil)
			if resp2.StatusCode != http.StatusOK || string(body2) != base.Expect.Ask.Won {
				t.Fatalf("second response: %d %q", resp2.StatusCode, body2)
			}
			synctest.Wait()

			unblockPy()
			res1 := <-bigDone
			if res1.err != nil || res1.resp.StatusCode != http.StatusRequestEntityTooLarge {
				t.Fatalf("big request res=%+v", res1)
			}
			h.waitInflight()

			pairs := h.assertPairs(t)
			if len(pairs) != 2 || pairs[0]["end"] != "failed.body" || pairs[1]["end"] != "same" {
				t.Fatalf("pairs=%+v", pairs)
			}
		})
	})
}

// TestSettleComparisonStreamsBodyAndLogsOverLimitAfterUpstream verifies that
// the comparison-only path streams request chunks to Python as they arrive,
// compares the completed body as same, and logs failed.body for an over-limit
// body only after the upstream has finished.
func TestSettleComparisonStreamsBodyAndLogsOverLimitAfterUpstream(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")

	t.Run("streams first chunk before second is sent and compares same", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			mid := len(base.Body) / 2
			gotFirst := make(chan struct{})
			h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
				buf := make([]byte, mid)
				if _, err := io.ReadFull(r.Body, buf); err != nil {
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				close(gotFirst)
				rest, err := io.ReadAll(r.Body)
				if err != nil || string(buf)+string(rest) != base.Body {
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(base.Expect.Ask.Won))
			})

			pr, pw := io.Pipe()
			defer pw.Close()
			req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, pr)
			if err != nil {
				t.Fatal(err)
			}
			req.ContentLength = -1
			req.Header.Set(TokenHeader, token)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(settlementModeHeader, "async-v1")

			done := make(chan postResult, 1)
			go func() {
				done <- h.doRequest(req)
			}()

			if _, err := pw.Write([]byte(base.Body[:mid])); err != nil {
				t.Fatal(err)
			}
			// Upstream must signal receipt of the first chunk before the second
			// chunk is written.
			awaitSignal(t, gotFirst, done, "Python got the first chunk")
			if _, err := pw.Write([]byte(base.Body[mid:])); err != nil {
				t.Fatal(err)
			}
			_ = pw.Close()

			res := <-done
			h.waitInflight()
			if res.err != nil {
				t.Fatalf("request failed: %v", res.err)
			}
			if res.resp.StatusCode != http.StatusOK || string(res.body) != base.Expect.Ask.Won {
				t.Fatalf("response: %d %q", res.resp.StatusCode, res.body)
			}
			ended := h.assertPairs(t)
			if ended[0]["end"] != "same" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v", ended[0])
			}
		})
	})

	for _, tc := range []struct {
		name      string
		chunked   bool
		answering bool
	}{
		{"comparison chunked over limit", true, false},
		{"comparison declared over limit", false, false},
		{"answering chunked over limit", true, true},
	} {
		t.Run("failed.body logged only after upstream finishes/"+tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				var polMut func(*routingsnapshot.EdgePolicy)
				if tc.answering {
					polMut = func(p *routingsnapshot.EdgePolicy) {
						ws := []string{base.Settle.WorkspaceID}
						p.FastpathEdgeSettles.AnswerWorkspaces = &ws
					}
				}
				h := newSettleHarness(t, base, nil, polMut, nil)
				pyReadAll := make(chan struct{})
				pyRelease := make(chan struct{})
				unblockPy := sync.OnceFunc(func() { close(pyRelease) })
				defer unblockPy()

				h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					close(pyReadAll)
					<-pyRelease
					w.WriteHeader(http.StatusRequestEntityTooLarge)
				})

				big := strings.Repeat("z", maxBody+10)
				var bodyReader io.Reader = strings.NewReader(big)
				if tc.chunked {
					bodyReader = io.NopCloser(strings.NewReader(big))
				}
				req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath, bodyReader)
				if err != nil {
					t.Fatal(err)
				}
				if tc.chunked {
					req.ContentLength = -1
				}
				req.Header.Set(TokenHeader, token)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set(settlementModeHeader, "async-v1")

				done := make(chan postResult, 1)
				go func() {
					done <- h.doRequest(req)
				}()

				awaitSignal(t, pyReadAll, done, "Python read the body")
				synctest.Wait()
				if lines := h.linesWith("fastpath.settle_apart "); len(lines) != 0 {
					t.Fatalf("failed.body logged before upstream finished: %v", lines)
				}

				unblockPy()
				res := <-done
				h.waitInflight()
				if res.err != nil {
					t.Fatalf("request failed: %v", res.err)
				}
				if res.resp.StatusCode != http.StatusRequestEntityTooLarge {
					t.Fatalf("status %d, want 413", res.resp.StatusCode)
				}
				ended := h.assertPairs(t)
				if ended[0]["end"] != "failed.body" || ended[0]["authorization_id"] != "-" {
					t.Fatalf("ended=%+v", ended[0])
				}
			})
		})
	}
}

// TestSettleSettledRowDistinguishesUnansweredLostAndGap verifies that when an
// eligible marked settle finds its row already settled, an uncaptured or
// unreadable Python answer ends unanswered, a captured losing answer ends
// passed.settled, and a captured winning 200 ends gap.settled.
func TestSettleSettledRowDistinguishesUnansweredLostAndGap(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	settledRow := settleVectorNamed(t, "refuse_settled_normal").Row.toSettleRow(t)
	settledRow.AuthorizationID = base.Row.AuthorizationID

	t.Run("answer cut short ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				hj, ok := w.(http.Hijacker)
				if !ok {
					t.Error("no hijacker")
					return
				}
				conn, buf, err := hj.Hijack()
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = buf.WriteString("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"data\":")
				_ = buf.Flush()
				_ = conn.Close()
			})
			_ = h.tryPost(base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want unanswered", ended[0])
			}
		})
	})

	t.Run("caller leaves before answer finishes ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			flushed := make(chan struct{})
			pyDone := make(chan struct{})
			h.setPython(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"data":`))
				w.(http.Flusher).Flush()
				close(flushed)
				<-r.Context().Done()
				close(pyDone)
			})
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, h.server.URL+settlePath, strings.NewReader(base.Body))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set(TokenHeader, token)
			req.Header.Set(settlementModeHeader, "async-v1")
			resp, err := h.client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			<-flushed
			cancel()
			_ = resp.Body.Close()
			<-pyDone
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want unanswered", ended[0])
			}
		})
	})

	t.Run("unreadable encoding ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Encoding", "br")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("compressed"))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want unanswered", ended[0])
			}
		})
	})

	t.Run("malformed 200 body ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("not-json"))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want unanswered", ended[0])
			}
		})
	})

	t.Run("503 retry answer ends unanswered", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"error":{"code":503}}`))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "unanswered" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want unanswered", ended[0])
			}
		})
	})

	t.Run("captured losing 409 ends passed.settled", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(competingConflict409))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "passed.settled" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want passed.settled", ended[0])
			}
		})
	})

	t.Run("captured winning 200 ends gap.settled", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.rows.by[base.Row.AuthorizationID] = settledRow
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(base.Expect.Ask.Won))
			})
			h.post(t, base.Body, nil)
			h.waitInflight()
			ended := h.assertPairs(t)
			if ended[0]["end"] != "gap.settled" || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
				t.Fatalf("ended=%+v, want gap.settled", ended[0])
			}
		})
	})

	// A 200 of Python's is an accepted or a duplicate settle. Any other acceptance,
	// though it is a string, establishes neither a winner nor a refusal.
	for _, c := range []struct{ name, status, want string }{
		{"empty acceptance status ends unanswered", `""`, "unanswered"},
		{"unknown acceptance status ends unanswered", `"queued"`, "unanswered"},
		{"accepted 200 ends passed.settled", `"accepted"`, "passed.settled"},
	} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newSettleHarness(t, base, nil, nil, nil)
				h.rows.by[base.Row.AuthorizationID] = settledRow
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"data":{"acceptance":{"status":` + c.status + `}}}`))
				})
				h.post(t, base.Body, nil)
				h.waitInflight()
				ended := h.assertPairs(t)
				if ended[0]["end"] != c.want || ended[0]["authorization_id"] != base.Settle.AuthorizationID {
					t.Fatalf("ended=%+v, want %s", ended[0], c.want)
				}
			})
		})
	}
}

// TestSettleApartLineDoesNotHoldTheAnswer: a settle that ends counted apart has
// its line written off the request's goroutine, so a journal that does not take
// the line leaves the caller's answer whole: a chunked answer reaches its end.
func TestSettleApartLineDoesNotHoldTheAnswer(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		journal := make(chan struct{})
		releaseJournal := sync.OnceFunc(func() { close(journal) })
		defer releaseJournal()
		h := newSettleHarness(t, base, func(cfg *Config) {
			write := cfg.Logf
			cfg.Logf = func(format string, args ...any) {
				if strings.HasPrefix(fmt.Sprintf(format, args...), "fastpath.settle_apart ") {
					<-journal
				}
				write(format, args...)
			}
		}, nil, nil)
		h.setPythonStream(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			won := base.Expect.Ask.Won
			_, _ = w.Write([]byte(won[:1]))
			w.(http.Flusher).Flush()
			_, _ = w.Write([]byte(won[1:]))
		})
		// A declared length over the limit is passed on unread and ends failed.body.
		req, err := http.NewRequest(http.MethodPost, h.server.URL+settlePath,
			strings.NewReader(strings.Repeat("x", maxBody+5)))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(TokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(settlementModeHeader, "async-v1")
		res := h.doRequest(req)
		if res.err != nil || res.resp.StatusCode != http.StatusOK || string(res.body) != base.Expect.Ask.Won {
			t.Fatalf("answer %+v %q, want Python's whole", res.err, res.body)
		}
		if !slices.Equal(res.resp.TransferEncoding, []string{"chunked"}) {
			t.Fatalf("transfer encoding %v, want chunked", res.resp.TransferEncoding)
		}
		h.waitInflight()
		synctest.Wait()
		if lines := h.logs.with("fastpath.settle_apart "); len(lines) != 0 {
			t.Fatalf("written while the journal held it: %v", lines)
		}
		// The stop waits for the line before it writes its last totals: a process
		// that ends with a line still waiting would lose it.
		stopped := make(chan struct{})
		go func() {
			h.edge.WaitSettles(context.Background())
			close(stopped)
		}()
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("the stop returned with a line still waiting for the journal")
		default:
		}
		releaseJournal()
		<-stopped
		var order []string
		for _, l := range h.logs.with("fastpath") {
			if strings.HasPrefix(l, "fastpath.settle_apart ") || strings.HasPrefix(l, settlesTotalPrefix) {
				order = append(order, l)
			}
		}
		if len(order) != 2 || logFields(order[0])["end"] != "failed.body" || logFields(order[1])["last"] != "1" {
			t.Fatalf("lines %v, want failed.body's and then the last totals", order)
		}
	})
}

// TestSettleApartLinesWaitInOrderAndAreBounded: the lines that wait for the
// journal are written in the order that their settles ended, and no more than
// maxSettleApartQueued wait: one past them is not written, and its number shows
// the totals that it is missing.
func TestSettleApartLinesWaitInOrderAndAreBounded(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		journal := make(chan struct{})
		releaseJournal := sync.OnceFunc(func() { close(journal) })
		defer releaseJournal()
		logs := &logLines{}
		s, err := newSettles(SettleConfig{}, time.Now, func(format string, args ...any) {
			<-journal
			logs.logf(format, args...)
		}, time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		end := func() {
			req := s.beginRequest()
			req.finish("gwa-1", "failed.busy")
			s.inflight.Done()
		}
		// The first is taken by the writer, which waits on the journal with it.
		end()
		synctest.Wait()
		const past = 5
		for range maxSettleApartQueued + past {
			end()
		}
		releaseJournal()
		s.waitAparts()
		lines := logs.with("fastpath.settle_apart ")
		if len(lines) != 1+maxSettleApartQueued {
			t.Fatalf("%d lines, want %d", len(lines), 1+maxSettleApartQueued)
		}
		for i, l := range lines {
			if n := logFields(l)["number"]; n != strconv.Itoa(i+1) {
				t.Fatalf("line %d has number %s", i, n)
			}
		}
		if got := s.totals["failed.busy"]; got != 1+maxSettleApartQueued+past {
			t.Fatalf("totals counted %d, want every settle", got)
		}
	})
}

// TestSettleApartConcurrentFinishesQueueInNumberOrder verifies that concurrent
// apart finishes enter the apart queue in their numbers' order.
func TestSettleApartConcurrentFinishesQueueInNumberOrder(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		journal := make(chan struct{})
		releaseJournal := sync.OnceFunc(func() { close(journal) })
		defer releaseJournal()

		logs := &logLines{}
		s, err := newSettles(SettleConfig{}, time.Now, func(format string, args ...any) {
			<-journal
			logs.logf(format, args...)
		}, time.Minute)
		if err != nil {
			t.Fatal(err)
		}

		// Hold line 1 in the writer so subsequent finishes stay in apartQueue.
		req0 := s.beginRequest()
		req0.finish("gwa-0", "failed.busy")
		s.inflight.Done()
		synctest.Wait()

		startSecond := make(chan struct{})
		secondDone := make(chan struct{})
		var paused atomic.Bool
		s.beforeApart = func() {
			if !paused.CompareAndSwap(false, true) {
				return
			}
			close(startSecond)
			if s.mu.TryLock() {
				s.mu.Unlock()
				<-secondDone
			} else {
				runtime.Gosched()
			}
		}

		req1 := s.beginRequest()
		req2 := s.beginRequest()
		go func() {
			<-startSecond
			req2.finish("gwa-2", "failed.busy")
			s.inflight.Done()
			close(secondDone)
		}()
		synctest.Wait()

		req1.finish("gwa-1", "failed.busy")
		s.inflight.Done()
		<-secondDone

		s.beforeApart = nil
		const burst = 16
		var wg sync.WaitGroup
		for i := range burst {
			req := s.beginRequest()
			authID := fmt.Sprintf("gwa-burst-%d", i)
			wg.Add(1)
			go func() {
				defer wg.Done()
				req.finish(authID, "failed.busy")
				s.inflight.Done()
			}()
		}
		wg.Wait()

		releaseJournal()
		s.waitAparts()

		lines := logs.with("fastpath.settle_apart ")
		wantCount := 1 + 2 + burst
		if len(lines) != wantCount {
			t.Fatalf("%d lines, want %d", len(lines), wantCount)
		}
		for i, l := range lines {
			if n := logFields(l)["number"]; n != strconv.Itoa(i+1) {
				t.Fatalf("line %d has number %s, want %d (%s)", i, n, i+1, l)
			}
		}
		if got := logFields(lines[1])["authorization_id"]; got != "gwa-1" {
			t.Fatalf("line 1 authorization_id=%s, want gwa-1", got)
		}
		if got := logFields(lines[2])["authorization_id"]; got != "gwa-2" {
			t.Fatalf("line 2 authorization_id=%s, want gwa-2", got)
		}
	})
}

// TestSettleApartFullQueueDropsHigherNumber verifies that when one slot remains
// in apartQueue and two finishes run concurrently, the lower number takes the
// slot and the higher number is left out.
func TestSettleApartFullQueueDropsHigherNumber(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		journal := make(chan struct{})
		releaseJournal := sync.OnceFunc(func() { close(journal) })
		defer releaseJournal()

		logs := &logLines{}
		s, err := newSettles(SettleConfig{}, time.Now, func(format string, args ...any) {
			<-journal
			logs.logf(format, args...)
		}, time.Minute)
		if err != nil {
			t.Fatal(err)
		}

		end := func(authID string) {
			req := s.beginRequest()
			req.finish(authID, "failed.busy")
			s.inflight.Done()
		}
		// Hold line 1 in the writer, then fill all but one queue slot.
		end("gwa-0")
		synctest.Wait()
		for range maxSettleApartQueued - 1 {
			end("gwa-fill")
		}

		startSecond := make(chan struct{})
		secondDone := make(chan struct{})
		var paused atomic.Bool
		s.beforeApart = func() {
			if !paused.CompareAndSwap(false, true) {
				return
			}
			close(startSecond)
			if s.mu.TryLock() {
				s.mu.Unlock()
				<-secondDone
			} else {
				runtime.Gosched()
			}
		}

		req1 := s.beginRequest()
		req2 := s.beginRequest()
		go func() {
			<-startSecond
			req2.finish("gwa-high", "failed.busy")
			s.inflight.Done()
			close(secondDone)
		}()
		synctest.Wait()

		req1.finish("gwa-low", "failed.busy")
		s.inflight.Done()
		<-secondDone

		releaseJournal()
		s.waitAparts()

		lines := logs.with("fastpath.settle_apart ")
		wantQueued := 1 + maxSettleApartQueued
		if len(lines) != wantQueued {
			t.Fatalf("%d lines, want %d", len(lines), wantQueued)
		}
		for i, l := range lines {
			if n := logFields(l)["number"]; n != strconv.Itoa(i+1) {
				t.Fatalf("line %d has number %s, want %d (%s)", i, n, i+1, l)
			}
		}
		last := logFields(lines[len(lines)-1])
		if last["number"] != strconv.Itoa(wantQueued) || last["authorization_id"] != "gwa-low" {
			t.Fatalf("last queued line=%v, want number=%d authorization_id=gwa-low", last, wantQueued)
		}
		if got := s.totals["failed.busy"]; got != int64(wantQueued+1) {
			t.Fatalf("totals counted %d, want %d", got, wantQueued+1)
		}
	})
}

// TestSettleMinuteLineWrittenBeforePendingLookupsReturn verifies that the
// minute worker writes the period's totals before retrying pending record
// lookups, while WaitSettles still runs final retries before last=1.
func TestSettleMinuteLineWrittenBeforePendingLookupsReturn(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")
	bubble.Test(t, func(t *testing.T) {
		row, _, ourFull, _ := withSealedEnvelope(t, base, "lease-minute-first")
		otherFull := strings.Replace(string(ourFull), `"shard":16`, `"shard":9`, 1)
		otherSum := sha256.Sum256([]byte(otherFull))
		h := newSettleHarness(t, base, func(cfg *Config) {
			cfg.ShadowEvery = time.Minute
			cfg.Settles.ReadWithin = 5 * time.Second
		}, nil, nil)
		h.rows.by[row.AuthorizationID] = row
		h.admitter.dispFn = func(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
			return frontdoor.DispositionAnswer{
				Status: frontdoor.Settled, Outcome: "settled",
				Cost: base.Expect.Ask.Charge, CostKnown: true, Digest: otherSum[:],
			}
		}

		// Queue two pending record diffs whose initial lookups miss.
		h.post(t, base.Body, nil)
		h.post(t, base.Body, nil)
		h.waitInflight()
		if len(h.linesWith(settleMembersPrefix)) != 0 {
			t.Fatalf("logged diff before periodic retry")
		}

		entered := make(chan struct{})
		release := make(chan struct{})
		unblock := sync.OnceFunc(func() { close(release) })
		var enterOnce sync.Once
		h.records.mu.Lock()
		h.records.stagedHook = func(ctx context.Context, _ string, _ []byte) (store.StagedRecord, bool, error) {
			enterOnce.Do(func() { close(entered) })
			<-release
			return store.StagedRecord{
				AuthorizationID: "lease-minute-first",
				Digest:          otherSum[:],
				Body:            []byte(otherFull),
			}, true, nil
		}
		h.records.mu.Unlock()

		runCtx, cancelRun := context.WithCancel(context.Background())
		runDone := make(chan struct{})
		go func() {
			h.edge.settles.run(runCtx)
			close(runDone)
		}()
		defer func() {
			unblock()
			cancelRun()
			<-runDone
		}()

		time.Sleep(time.Minute)
		<-entered

		// The minute totals line must already be written before any lookup returns.
		totals := h.linesWith(settlesTotalPrefix)
		if len(totals) != 1 || logFields(totals[0])["last"] != "0" ||
			logFields(totals[0])["totals"] != `{"arrived":2,"differs":2}` {
			t.Fatalf("minute totals before lookups returned=%v, want one last=0 line", totals)
		}
		if diffs := h.linesWith(settleMembersPrefix); len(diffs) != 0 {
			t.Fatalf("diffs logged before lookups returned: %v", diffs)
		}

		unblock()
		synctest.Wait()
		if diffs := h.linesWith(settleMembersPrefix); len(diffs) != 2 {
			t.Fatalf("diffs after lookups returned=%v, want 2", diffs)
		}

		cancelRun()
		<-runDone
		h.edge.WaitSettles(context.Background())
		totals = h.linesWith(settlesTotalPrefix)
		if len(totals) != 2 || logFields(totals[1])["last"] != "1" {
			t.Fatalf("totals after WaitSettles=%v, want [last=0, last=1]", totals)
		}
	})
}

// TestSettleAnswerSetsEdgeOrigin checks that settles.answer marks its
// SettleByOwner call with origin "edge" without changing asyncsettle.Compose,
// while passed-through settles never call SettleByOwner and reach Python
// untouched.
func TestSettleAnswerSetsEdgeOrigin(t *testing.T) {
	held, others := settleIDs(t, "gwa-edge-origin", 1, 1)
	heldID, normalID := held[0], others[0]
	now := int64(1791979200)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	normalCase := mintSettleRequest(t, pub, priv, normalID, "ws-vec-1", now)
	heldCase := mintSettleRequest(t, pub, priv, heldID, "ws-vec-1", now)

	// asyncsettle.Compose itself keeps origin "async_v1".
	parsed, readWhy := asyncsettle.Read([]byte(normalCase.Body), normalCase.Rules.toAsyncRules(), normalCase.Now)
	if readWhy != asyncsettle.ReasonNone || parsed == nil {
		t.Fatalf("asyncsettle.Read failed: %v", readWhy)
	}
	composed, composeWhy := asyncsettle.Compose(parsed, normalCase.Row.toSettleRow(t), normalCase.ProviderName)
	if composeWhy != asyncsettle.ReasonNone || composed == nil {
		t.Fatalf("asyncsettle.Compose failed: %v", composeWhy)
	}
	if composed.Settle.Origin != "async_v1" {
		t.Fatalf("Compose Origin = %q, want async_v1", composed.Settle.Origin)
	}

	for _, mode := range []string{"workspaces", "percent"} {
		t.Run(mode, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				polMut := func(p *routingsnapshot.EdgePolicy) {
					ws := []string{"ws-vec-1"}
					p.FastpathEdgeSettles.AnswerWorkspaces = &ws
				}
				if mode == "percent" {
					polMut = func(p *routingsnapshot.EdgePolicy) {
						pct := int64(100)
						p.FastpathEdgeSettles.AnswerPercent = &pct
					}
				}
				h := newSettleHarness(t, normalCase, nil, polMut, nil)
				h.rows.by[heldCase.Row.AuthorizationID] = heldCase.Row.toSettleRow(t)
				normalDigest, _ := hex.DecodeString(normalCase.Expect.Ask.FullSHA256)
				heldDigest, _ := hex.DecodeString(heldCase.Expect.Ask.FullSHA256)
				h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
					return frontdoor.TerminalAnswer{
						Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: normalDigest,
					}, ""
				}
				h.admitter.dispFn = func(_ context.Context, _ frontdoor.DispositionOf) frontdoor.DispositionAnswer {
					return frontdoor.DispositionAnswer{
						Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: heldDigest,
					}
				}
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(heldCase.Expect.Ask.Won))
				})

				// Answered settle sends origin "edge" to SettleByOwner and never hits Python.
				resp, body := h.post(t, normalCase.Body, nil)
				h.waitInflight()
				if resp.StatusCode != http.StatusOK || string(body) != normalCase.Expect.Ask.Won {
					t.Fatalf("answered response: %d %q", resp.StatusCode, body)
				}
				if len(h.pyRequests()) != 0 {
					t.Fatalf("answered request reached python: %d", len(h.pyRequests()))
				}
				h.admitter.mu.Lock()
				calls := slices.Clone(h.admitter.settled)
				h.admitter.mu.Unlock()
				if len(calls) != 1 || calls[0].Origin != "edge" {
					t.Fatalf("SettleByOwner calls = %+v, want one call with Origin=edge", calls)
				}

				// Held-back settle passes through to Python without calling SettleByOwner.
				resp, body = h.post(t, heldCase.Body, nil)
				h.waitInflight()
				if resp.StatusCode != http.StatusOK || string(body) != heldCase.Expect.Ask.Won {
					t.Fatalf("held-back response: %d %q", resp.StatusCode, body)
				}
				pyReqs := h.pyRequests()
				if len(pyReqs) != 1 {
					t.Fatalf("held-back python forward: count=%d", len(pyReqs))
				}
				h.assertHandoff(t, pyReqs[0], http.MethodPost, settlePath, "", heldCase.Body, settlePostHeaders(nil), Absent)
				if sCalls, _ := h.admitter.counts(); sCalls != 1 {
					t.Fatalf("held-back called SettleByOwner: total=%d, want 1", sCalls)
				}
			})
		})
	}
}

// TestSettleTryPostReturnsErrorThroughChannel verifies that a transport or
// body read error in a child goroutine returns through the result channel
// rather than stranding the completion signal via t.Fatal.
func TestSettleTryPostReturnsErrorThroughChannel(t *testing.T) {
	base := settleVectorNamed(t, "chat_stream_minimal")

	t.Run("transport error", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.server.Close()
			done := make(chan postResult, 1)
			go func() {
				done <- h.tryPost(base.Body, nil)
			}()
			res := <-done
			if res.err == nil {
				t.Fatal("expected transport error from closed server, got nil")
			}
		})
	})

	t.Run("response read error", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, base, nil, nil, nil)
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				hj, ok := w.(http.Hijacker)
				if !ok {
					t.Error("no hijacker")
					return
				}
				conn, buf, err := hj.Hijack()
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = buf.WriteString("HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\nshort")
				_ = buf.Flush()
				_ = conn.Close()
			})
			done := make(chan postResult, 1)
			go func() {
				done <- h.tryPost(base.Body, nil)
			}()
			res := <-done
			if res.err == nil {
				t.Fatal("expected read error from truncated response, got nil")
			}
		})
	})
}

// panicAtEndpoints has each lookup of an endpoint panic from now on: which a
// settle's work does once its row was read.
func (h *settleHarness) panicAtEndpoints() {
	held := *h.edge.poller.current.Load()
	snap := *held.snapshot
	snap.Endpoints, held.snapshot = nil, &snap // its index has them still
	h.edge.poller.current.Store(&held)
}

// TestSettleNotStreamingAnsweringAndTotals verifies Decision 6 of step 17:
//   - Streams and unmarked non-streaming settles keep not_streaming omitted from
//     the totals line (byte-for-byte identical to today).
//   - Step 11's hundredth of the unmarked ones is in held_back, as it was
//     before step 17, whichever way the setting is.
//   - Without fastpath_edge_settle_not_streaming, marked non-streaming settles
//     pass to Python, compare (same), stay out of held_back, and are counted in
//     both totals and not_streaming.
//   - With fastpath_edge_settle_not_streaming and answer_percent 100, marked
//     non-streaming settles are answered by the edge (counted in totals and
//     not_streaming), except step 11's hundredth which compares and is counted
//     in totals, held_back and not_streaming, and there as held_back.<word> too.
//   - One whose work panics once its row is read counts as it would have
//     without, whether the edge answers it or compares it.
func TestSettleNotStreamingAnsweringAndTotals(t *testing.T) {
	held, others := settleIDs(t, "gwa-ns-settle", 2, 3)
	heldID, heldUnmarkedID := held[0], held[1]
	normalID, unmarkedID, streamID := others[0], others[1], others[2]
	now := int64(1791979200)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ws := "ws-vec-1"
	nsNormal := mintSettle(t, pub, priv, normalID, ws, now, false)
	nsHeld := mintSettle(t, pub, priv, heldID, ws, now, false)
	unmarked := func(id string) settleVectorCase {
		c := mintSettle(t, pub, priv, id, ws, now, false)
		c.Row.LeaseMark = nil
		if c.Row.Payload != nil {
			cleaned := strings.ReplaceAll(*c.Row.Payload, `"lease_mark":"settle",`, "")
			c.Row.Payload = &cleaned
		}
		return c
	}
	nsUnmarked, nsHeldUnmarked := unmarked(unmarkedID), unmarked(heldUnmarkedID)
	streamNormal := mintSettle(t, pub, priv, streamID, ws, now, true)

	t.Run("unmarked_and_streams_omit_not_streaming", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerAll := func(p *routingsnapshot.EdgePolicy) {
				pct := int64(100)
				p.FastpathEdgeSettles.AnswerPercent = &pct
			}
			h := newSettleHarness(t, streamNormal, nil, answerAll, nil)
			h.rows.by[nsUnmarked.Row.AuthorizationID] = nsUnmarked.Row.toSettleRow(t)
			h.rows.by[nsHeldUnmarked.Row.AuthorizationID] = nsHeldUnmarked.Row.toSettleRow(t)
			streamDigest, _ := hex.DecodeString(streamNormal.Expect.Ask.FullSHA256)
			h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{
					Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: streamDigest,
				}, ""
			}
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"status":"accepted"}`))
			})
			h.post(t, streamNormal.Body, nil)
			h.post(t, nsUnmarked.Body, nil)
			h.post(t, nsHeldUnmarked.Body, nil)
			h.waitInflight()
			h.edge.WaitSettles(context.Background())

			lines := h.linesWith(settlesTotalPrefix)
			lastLine := lines[len(lines)-1]
			wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
				strconv.FormatInt(now*1000, 10) +
				` totals={"answered":1,"arrived":3,"passed.not_marked":2} held_back={"passed.not_marked":1}`
			if lastLine != wantLine {
				t.Fatalf("got:  %s\nwant: %s", lastLine, wantLine)
			}
		})
	})

	t.Run("flag_off_compares_marked_not_streaming", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerAllFlagOff := func(p *routingsnapshot.EdgePolicy) {
				pct := int64(100)
				p.FastpathEdgeSettles.AnswerPercent = &pct
			}
			h := newSettleHarness(t, nsNormal, nil, answerAllFlagOff, nil)
			h.rows.by[nsHeld.Row.AuthorizationID] = nsHeld.Row.toSettleRow(t)
			digests := map[string][]byte{}
			wons := map[string]string{}
			for _, c := range []settleVectorCase{nsNormal, nsHeld} {
				d, _ := hex.DecodeString(c.Expect.Ask.FullSHA256)
				digests[c.Expect.Ask.Row.Admission] = d
				wons[c.Settle.AuthorizationID] = c.Expect.Ask.Won
			}
			h.admitter.dispFn = func(_ context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: digests[d.Row.Admission],
				}
			}
			for _, c := range []settleVectorCase{nsNormal, nsHeld} {
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(wons[c.Settle.AuthorizationID]))
				})
				h.post(t, c.Body, nil)
			}
			h.waitInflight()
			h.panicAtEndpoints()
			for _, c := range []settleVectorCase{nsNormal, nsHeld} {
				h.post(t, c.Body, nil)
			}
			h.waitInflight()
			if sCalls, _ := h.admitter.counts(); sCalls != 0 {
				t.Fatalf("flag off called SettleByOwner %d times, want 0", sCalls)
			}
			if len(h.pyRequests()) != 4 {
				t.Fatalf("flag off forwarded %d requests to python, want 4", len(h.pyRequests()))
			}
			h.edge.WaitSettles(context.Background())

			lines := h.linesWith(settlesTotalPrefix)
			lastLine := lines[len(lines)-1]
			wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
				strconv.FormatInt(now*1000, 10) +
				` totals={"arrived":4,"failed.panic":2,"same":2} held_back={} not_streaming={"failed.panic":2,"same":2}`
			if lastLine != wantLine {
				t.Fatalf("got:  %s\nwant: %s", lastLine, wantLine)
			}
		})
	})

	t.Run("flag_on_answers_marked_and_holds_back_step11_hundredth", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerNotStreaming := func(p *routingsnapshot.EdgePolicy) {
				pct := int64(100)
				on := true
				p.FastpathEdgeSettles.AnswerPercent = &pct
				p.FastpathEdgeSettleNotStreaming = &on
			}
			h := newSettleHarness(t, nsNormal, nil, answerNotStreaming, nil)
			h.rows.by[nsHeld.Row.AuthorizationID] = nsHeld.Row.toSettleRow(t)
			h.rows.by[nsUnmarked.Row.AuthorizationID] = nsUnmarked.Row.toSettleRow(t)
			h.rows.by[nsHeldUnmarked.Row.AuthorizationID] = nsHeldUnmarked.Row.toSettleRow(t)
			normalDigest, _ := hex.DecodeString(nsNormal.Expect.Ask.FullSHA256)
			heldDigest, _ := hex.DecodeString(nsHeld.Expect.Ask.FullSHA256)
			h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{
					Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: normalDigest,
				}, ""
			}
			h.admitter.dispFn = func(_ context.Context, _ frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: heldDigest,
				}
			}

			// 1. Marked non-streaming, normal id: answered by edge.
			resp, body := h.post(t, nsNormal.Body, nil)
			if resp.StatusCode != http.StatusOK || string(body) != nsNormal.Expect.Ask.Won {
				t.Fatalf("answered response: %d %q", resp.StatusCode, body)
			}
			if len(h.pyRequests()) != 0 {
				t.Fatalf("answered non-streaming reached python: %d", len(h.pyRequests()))
			}
			if sCalls, _ := h.admitter.counts(); sCalls != 1 {
				t.Fatalf("SettleByOwner calls = %d, want 1", sCalls)
			}

			// 2. Marked non-streaming, step 11 held-back id: passed to Python and compared.
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(nsHeld.Expect.Ask.Won))
			})
			resp, body = h.post(t, nsHeld.Body, nil)
			if resp.StatusCode != http.StatusOK || string(body) != nsHeld.Expect.Ask.Won {
				t.Fatalf("held-back response: %d %q", resp.StatusCode, body)
			}

			// 3. Unmarked non-streaming, normal id: passed to Python (passed.not_marked),
			// NOT counted in not_streaming.
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"status":"accepted"}`))
			})
			h.post(t, nsUnmarked.Body, nil)
			h.post(t, nsHeldUnmarked.Body, nil)

			// 4. Marked non-streaming, normal id, whose answer panics: passed to
			// Python, and still one of those that do not stream.
			h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) { panic("boom") }
			h.post(t, nsNormal.Body, nil)
			h.waitInflight()

			// 5. The same, and the held-back one, when the lookup after their
			// rows' reads panics.
			h.panicAtEndpoints()
			h.post(t, nsNormal.Body, nil)
			h.post(t, nsHeld.Body, nil)

			h.waitInflight()
			if len(h.pyRequests()) != 6 {
				t.Fatalf("python forwarded count = %d, want 6 (held-back, two unmarked and three panics)", len(h.pyRequests()))
			}
			h.edge.WaitSettles(context.Background())

			lines := h.linesWith(settlesTotalPrefix)
			lastLine := lines[len(lines)-1]
			wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
				strconv.FormatInt(now*1000, 10) +
				` totals={"answered":1,"arrived":7,"failed.panic":3,"passed.not_marked":2,"same":1}` +
				` held_back={"failed.panic":1,"passed.not_marked":1,"same":1}` +
				` not_streaming={"answered":1,"failed.panic":3,"held_back.failed.panic":1,"held_back.same":1,"same":1}`
			if lastLine != wantLine {
				t.Fatalf("got:  %s\nwant: %s", lastLine, wantLine)
			}
		})
	})
}

// TestSettleMessagesAnsweringAndTotals verifies step 15's answering and totals rules:
//   - Without fastpath_edge_settle_messages (even with answer_percent 100 and
//     fastpath_edge_settle_not_streaming on), marked messages settles (both
//     streamed and non-streamed) pass to Python, compare (same), stay out of
//     held_back and not_streaming, and count in totals and messages.
//   - A messages stream is never answered as an ordinary stream when
//     fastpath_edge_settle_messages is off.
//   - With fastpath_edge_settle_messages and answer_percent 100, marked messages
//     settles (streamed and non-streamed) are answered by the edge, step 11's
//     hundredth compares and counts in totals, held_back and messages (there as
//     held_back.<word> too), unmarked messages stays out of messages, and panics after the row read still count
//     in messages.
//   - When both not_streaming and messages are non-empty, messages={...} prints
//     right after not_streaming={...}; when messages is empty it is omitted.
func TestSettleMessagesAnsweringAndTotals(t *testing.T) {
	held, others := settleIDs(t, "gwa-msg-settle", 2, 4)
	heldStreamID, heldPlainID := held[0], held[1]
	normalStreamID, normalPlainID, unmarkedID, nsID := others[0], others[1], others[2], others[3]
	now := int64(1791979200)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ws := "ws-vec-1"
	msgStream := mintSettleRoute(t, pub, priv, normalStreamID, ws, now, "messages", true, gwauth.StageDLeasedMessages)
	msgPlain := mintSettleRoute(t, pub, priv, normalPlainID, ws, now, "messages", false, gwauth.StageDLeasedMessages)
	msgHeldStream := mintSettleRoute(t, pub, priv, heldStreamID, ws, now, "messages", true, gwauth.StageDLeasedMessages)
	msgHeldPlain := mintSettleRoute(t, pub, priv, heldPlainID, ws, now, "messages", false, gwauth.StageDLeasedMessages)
	msgUnmarked := mintSettleRoute(t, pub, priv, unmarkedID, ws, now, "messages", true, gwauth.StageDLeasedMessages)
	msgUnmarked.Row.LeaseMark = nil
	if msgUnmarked.Row.Payload != nil {
		cleaned := strings.ReplaceAll(*msgUnmarked.Row.Payload, `"lease_mark":"settle",`, "")
		msgUnmarked.Row.Payload = &cleaned
	}
	nsPlain := mintSettle(t, pub, priv, nsID, ws, now, false)

	t.Run("flag_off_compares_stream_and_non_stream_never_answers_as_stream", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerAllButMessages := func(p *routingsnapshot.EdgePolicy) {
				pct := int64(100)
				on := true
				p.FastpathEdgeSettles.AnswerPercent = &pct
				// Turning step 17's answer flag on must NOT answer messages settles.
				p.FastpathEdgeSettleNotStreaming = &on
			}
			h := newSettleHarness(t, msgStream, nil, answerAllButMessages, nil)
			h.rows.by[msgPlain.Row.AuthorizationID] = msgPlain.Row.toSettleRow(t)
			h.rows.by[msgHeldStream.Row.AuthorizationID] = msgHeldStream.Row.toSettleRow(t)
			digests := map[string][]byte{}
			wons := map[string]string{}
			for _, c := range []settleVectorCase{msgStream, msgPlain, msgHeldStream} {
				d, _ := hex.DecodeString(c.Expect.Ask.FullSHA256)
				digests[c.Expect.Ask.Row.Admission] = d
				wons[c.Settle.AuthorizationID] = c.Expect.Ask.Won
			}
			h.admitter.dispFn = func(_ context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: digests[d.Row.Admission],
				}
			}
			for _, c := range []settleVectorCase{msgStream, msgPlain, msgHeldStream} {
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(wons[c.Settle.AuthorizationID]))
				})
				h.post(t, c.Body, nil)
			}
			h.waitInflight()
			if sCalls, _ := h.admitter.counts(); sCalls != 0 {
				t.Fatalf("flag off called SettleByOwner %d times, want 0", sCalls)
			}
			if len(h.pyRequests()) != 3 {
				t.Fatalf("flag off forwarded %d requests to python, want 3", len(h.pyRequests()))
			}
			h.edge.WaitSettles(context.Background())

			lines := h.linesWith(settlesTotalPrefix)
			lastLine := lines[len(lines)-1]
			// Neither in held_back nor in not_streaming; printed in messages={...}.
			wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
				strconv.FormatInt(now*1000, 10) +
				` totals={"arrived":3,"same":3} held_back={} messages={"same":3}`
			if lastLine != wantLine {
				t.Fatalf("got:  %s\nwant: %s", lastLine, wantLine)
			}
		})
	})

	t.Run("answers_need_no_switch_of_step_17", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newSettleHarness(t, msgStream, nil, func(p *routingsnapshot.EdgePolicy) {
				pct, on := int64(100), true
				p.FastpathEdgeSettles.AnswerPercent = &pct
				p.FastpathEdgeSettleMessages = &on
				if p.FastpathEdgeSettleNotStreaming != nil || p.FastpathNotStreamingPercent != nil {
					t.Error("the policy has a member of step 17")
				}
			}, nil)
			cases := []settleVectorCase{msgStream, msgPlain, nsPlain}
			digests := map[string][]byte{}
			for _, c := range cases {
				h.rows.by[c.Row.AuthorizationID] = c.Row.toSettleRow(t)
				digests[c.Expect.Ask.Row.Admission], _ = hex.DecodeString(c.Expect.Ask.FullSHA256)
			}
			h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{
					Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: digests[s.Row.Admission],
				}, ""
			}
			h.admitter.dispFn = func(_ context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: digests[d.Row.Admission],
				}
			}
			for i, c := range cases {
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(c.Expect.Ask.Won))
				})
				resp, body := h.post(t, c.Body, nil)
				if resp.StatusCode != http.StatusOK || string(body) != c.Expect.Ask.Won {
					t.Fatalf("%s: %d %q", c.Name, resp.StatusCode, body)
				}
				// The chat request that does not stream is step 17's, and still Python's.
				if want := i / 2; len(h.pyRequests()) != want {
					t.Fatalf("%s: %d requests reached python, want %d", c.Name, len(h.pyRequests()), want)
				}
			}
			h.waitInflight()
			h.edge.WaitSettles(context.Background())
			lines := h.linesWith(settlesTotalPrefix)
			if last := lines[len(lines)-1]; !strings.HasSuffix(last,
				` totals={"answered":2,"arrived":3,"same":1} held_back={} not_streaming={"same":1} messages={"answered":2}`) {
				t.Fatal(last)
			}
		})
	})

	t.Run("flag_on_answers_both_and_prints_messages_after_not_streaming", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			answerBoth := func(p *routingsnapshot.EdgePolicy) {
				pct := int64(100)
				on := true
				p.FastpathEdgeSettles.AnswerPercent = &pct
				p.FastpathEdgeSettleNotStreaming = &on
				p.FastpathEdgeSettleMessages = &on
			}
			h := newSettleHarness(t, msgStream, nil, answerBoth, nil)
			for _, c := range []settleVectorCase{msgPlain, msgHeldStream, msgHeldPlain, msgUnmarked, nsPlain} {
				h.rows.by[c.Row.AuthorizationID] = c.Row.toSettleRow(t)
			}
			digests := map[string][]byte{}
			for _, c := range []settleVectorCase{msgStream, msgPlain, msgHeldStream, msgHeldPlain, nsPlain} {
				d, _ := hex.DecodeString(c.Expect.Ask.FullSHA256)
				digests[c.Expect.Ask.Row.Admission] = d
			}
			h.admitter.settleFn = func(_ context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
				return frontdoor.TerminalAnswer{
					Status: frontdoor.Won, Kind: record.Settle, Charge: s.Charge, Digest: digests[s.Row.Admission],
				}, ""
			}
			h.admitter.dispFn = func(_ context.Context, d frontdoor.DispositionOf) frontdoor.DispositionAnswer {
				return frontdoor.DispositionAnswer{
					Status: frontdoor.Settled, Outcome: "settled", Cost: 200, CostKnown: true, Digest: digests[d.Row.Admission],
				}
			}

			// 1. Marked messages stream, marked messages non-stream, and marked non-streaming chat: all answered by edge.
			for _, c := range []settleVectorCase{msgStream, msgPlain, nsPlain} {
				resp, body := h.post(t, c.Body, nil)
				if resp.StatusCode != http.StatusOK || string(body) != c.Expect.Ask.Won {
					t.Fatalf("%s answered response: %d %q", c.Name, resp.StatusCode, body)
				}
			}
			if len(h.pyRequests()) != 0 {
				t.Fatalf("answered settles reached python: %d", len(h.pyRequests()))
			}
			if sCalls, _ := h.admitter.counts(); sCalls != 3 {
				t.Fatalf("SettleByOwner calls = %d, want 3", sCalls)
			}

			// 2. Step 11 held-back messages (stream and non-stream): passed to Python and compared.
			for _, c := range []settleVectorCase{msgHeldStream, msgHeldPlain} {
				h.setPython(func(w http.ResponseWriter, _ *http.Request) {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(c.Expect.Ask.Won))
				})
				resp, body := h.post(t, c.Body, nil)
				if resp.StatusCode != http.StatusOK || string(body) != c.Expect.Ask.Won {
					t.Fatalf("%s held-back response: %d %q", c.Name, resp.StatusCode, body)
				}
			}

			// 3. Unmarked messages: passed to Python (passed.not_marked), NOT counted in messages.
			h.setPython(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"status":"accepted"}`))
			})
			h.post(t, msgUnmarked.Body, nil)

			// 4. Marked messages panic during SettleByOwner: passed to Python, counted in messages.
			h.admitter.settleFn = func(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) { panic("boom") }
			h.post(t, msgStream.Body, nil)
			h.waitInflight()
			if len(h.pyRequests()) != 4 {
				t.Fatalf("python forwarded count = %d, want 4", len(h.pyRequests()))
			}
			h.edge.WaitSettles(context.Background())

			lines := h.linesWith(settlesTotalPrefix)
			lastLine := lines[len(lines)-1]
			wantLine := settlesTotalPrefix + "process=" + h.edge.settles.process + " last=1 at_ms=" +
				strconv.FormatInt(now*1000, 10) +
				` totals={"answered":3,"arrived":7,"failed.panic":1,"passed.not_marked":1,"same":2}` +
				` held_back={"same":2}` +
				` not_streaming={"answered":1}` +
				` messages={"answered":2,"failed.panic":1,"held_back.same":2,"same":2}`
			if lastLine != wantLine {
				t.Fatalf("got:  %s\nwant: %s", lastLine, wantLine)
			}
		})
	})
}
