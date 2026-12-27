package edge

import (
	"bufio"
	"bytes"
	"cmp"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"go/ast"
	"go/constant"
	"go/parser"
	gotoken "go/token"
	"go/types"
	"io"
	"maps"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	hbTestToken = "hb-test-internal-token"
	hbDiffPref  = "<3>fastpath.heartbeat_differs "
)

type hbBodyReadTimeout struct {
	RequestHeaders  map[string]string `json:"request_headers"`
	Status          int               `json:"status"`
	ResponseBody    string            `json:"response_body"`
	ResponseHeaders map[string]string `json:"response_headers"`
}

type hbVectorFile struct {
	Generator              string            `json:"generator"`
	MaxRequestBodyBytes    int               `json:"max_request_body_bytes"`
	OmittedResponseHeaders []string          `json:"omitted_response_headers"`
	BodyReadTimeout        hbBodyReadTimeout `json:"body_read_timeout"`
	HashCases              []json.RawMessage `json:"hash_cases"`
	VerdictCases           []hbVerdictCase   `json:"verdict_cases"`
	PureCases              []json.RawMessage `json:"pure_cases"`
	RowCases               []json.RawMessage `json:"row_cases"`
	PassCases              []json.RawMessage `json:"pass_cases"`
	StreamCases            []hbStreamCase    `json:"stream_cases"`
}

type hbStreamStep struct {
	Name           string            `json:"name"`
	RequestHeaders map[string]string `json:"request_headers"`
	RequestBody    string            `json:"request_body"`
	Boot           hbBootVector      `json:"boot"`
	OwnerDeadline  string            `json:"owner_deadline"`
	Expect         hbVerdictExpect   `json:"expect"`
	PreOwner       hbVerdictExpect   `json:"pre_owner"`
}

type hbStreamCase struct {
	Name             string              `json:"name"`
	CatalogEndpoints []hbCatalogEndpoint `json:"catalog_endpoints"`
	Row              settleVectorRow     `json:"row"`
	Steps            []hbStreamStep      `json:"steps"`
}

type hbCatalogEndpoint struct {
	ID       string `json:"id"`
	Provider string `json:"provider"`
	ModelID  string `json:"model_id"`
}

type hbBootVector struct {
	State string `json:"state"`
	Kid   string `json:"kid"`
}

type hbOwnerAskRow struct {
	Admission string `json:"Admission"`
	Lease     string `json:"Lease"`
	EndOfLife string `json:"EndOfLife"`
}

type hbOwnerAsk struct {
	Envelope    string           `json:"envelope"`
	Row         hbOwnerAskRow    `json:"row"`
	GatewaySeq  int64            `json:"gateway_seq"`
	HashHex     string           `json:"hash_hex"`
	Usage       int64            `json:"usage"`
	Running     int64            `json:"running"`
	EchoGranted bool             `json:"echo_granted"`
	Basis       string           `json:"basis"`
	Counts      map[string]int64 `json:"counts"`
	Endpoint    string           `json:"endpoint"`
	Tell        bool             `json:"tell"`
}

type hbVerdictExpect struct {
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
	OwnerAsk        *hbOwnerAsk       `json:"owner_ask"`
}

type hbVerdictCase struct {
	Name             string              `json:"name"`
	CatalogEndpoints []hbCatalogEndpoint `json:"catalog_endpoints"`
	HeartbeatEnabled bool                `json:"heartbeat_enabled"`
	TypedRecords     bool                `json:"typed_records"`
	RowFound         bool                `json:"row_found"`
	Row              *settleVectorRow    `json:"row"`
	RequestHeaders   map[string]string   `json:"request_headers"`
	RequestBody      string              `json:"request_body"`
	Boot             hbBootVector        `json:"boot"`
	OwnerDeadline    string              `json:"owner_deadline"`
	Expect           hbVerdictExpect     `json:"expect"`
}

var loadedHeartbeatVectors = sync.OnceValues(func() (hbVectorFile, error) {
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_heartbeats_v1.json"))
	if err != nil {
		return hbVectorFile{}, err
	}
	var f hbVectorFile
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	dec.DisallowUnknownFields()
	if err := dec.Decode(&f); err != nil {
		return hbVectorFile{}, err
	}
	return f, nil
})

func heartbeatVectors(t *testing.T) []hbVerdictCase {
	t.Helper()
	f, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	if len(f.VerdictCases) < 50 {
		t.Fatalf("expected at least 50 heartbeat verdict vectors, got %d", len(f.VerdictCases))
	}
	return f.VerdictCases
}

func heartbeatVectorNamed(t *testing.T, name string) hbVerdictCase {
	t.Helper()
	for _, c := range heartbeatVectors(t) {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("no heartbeat vector named %q", name)
	return hbVerdictCase{}
}

type hbFakeRows struct {
	mu      sync.Mutex
	by      map[string]store.SettleRow
	reads   map[string]int
	readsAt map[string]int
	err     error
	hook    func(ctx context.Context, id string) (store.SettleRow, bool, error)
	hookAt  func(ctx context.Context, id string, at time.Time) (store.SettleRow, bool, error)
}

func (f *hbFakeRows) ReadSettleRow(ctx context.Context, id string) (store.SettleRow, bool, error) {
	f.mu.Lock()
	if f.reads == nil {
		f.reads = map[string]int{}
	}
	f.reads[id]++
	hook := f.hook
	err := f.err
	row, ok := f.by[id]
	f.mu.Unlock()
	if hook != nil {
		return hook(ctx, id)
	}
	if err != nil {
		return store.SettleRow{}, false, err
	}
	return row, ok, nil
}

func (f *hbFakeRows) ReadSettleRowAt(ctx context.Context, id string, at time.Time) (store.SettleRow, bool, error) {
	f.mu.Lock()
	if f.readsAt == nil {
		f.readsAt = map[string]int{}
	}
	f.readsAt[id]++
	hookAt := f.hookAt
	err := f.err
	row, ok := f.by[id]
	f.mu.Unlock()
	if hookAt != nil {
		return hookAt(ctx, id, at)
	}
	if err != nil {
		return store.SettleRow{}, false, err
	}
	return row, ok, nil
}

func (f *hbFakeRows) readCount(id string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.reads[id]
}

func (f *hbFakeRows) readAtCount(id string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.readsAt[id]
}

func (f *hbFakeRows) totalReads() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	total := 0
	for _, n := range f.reads {
		total += n
	}
	return total
}

type hbFakeBoots struct {
	mu   sync.Mutex
	by   map[string]Boot
	err  error
	hook func(ctx context.Context, kid string) (Boot, bool, error)
}

func (b *hbFakeBoots) Boot(ctx context.Context, kid string) (Boot, bool, error) {
	b.mu.Lock()
	hook := b.hook
	err := b.err
	boot, ok := b.by[kid]
	b.mu.Unlock()
	if hook != nil {
		return hook(ctx, kid)
	}
	if err != nil {
		return Boot{}, false, err
	}
	return boot, ok, nil
}

type hbSeenRequest struct {
	method  string
	path    string
	headers http.Header
	body    []byte
}

type hbEndEvent struct {
	number    int64
	authID    string
	seq       int64
	end       string
	diffClass string
}

type hbHarness struct {
	t        *testing.T
	now      time.Time
	nowMu    sync.Mutex
	edge     *Edge
	rows     *hbFakeRows
	boots    *hbFakeBoots
	logs     *logLines
	diffMu   sync.Mutex
	diffs    []string
	classes  atomic.Int64 // how many ends had a class of difference
	endedCh  chan hbEndEvent
	upMu     sync.Mutex
	upSaw    []hbSeenRequest
	upHandle func(w http.ResponseWriter, r *http.Request, body []byte)
	priv     ed25519.PrivateKey
	bootKid  string
	otherPrv ed25519.PrivateKey
	otherKid string
	snapPrv  ed25519.PrivateKey
	snapPub  ed25519.PublicKey
	snapKid  string
	cancel   context.CancelFunc
	runDone  chan struct{}
}

type hbOpts struct {
	nilHeartbeats    bool
	noRules          bool
	answerWorkspaces []string
	answerPercent    int
	admitter         Admitter
	holder           *LateAdmitter
	heartbeatEnabled *bool
	typedRecords     *bool
	endpoints        []hbCatalogEndpoint
	atOnce           int
	cacheSize        int
	readWithin       time.Duration
	policyExpired    bool
	snapshotExpired  bool
	startRun         bool
	transport        http.RoundTripper
	logDiff          func(line string)
}

func hbBootKey(seed byte) (ed25519.PrivateKey, ed25519.PublicKey) {
	var b [ed25519.SeedSize]byte
	for i := range b {
		b[i] = seed
	}
	priv := ed25519.NewKeyFromSeed(b[:])
	return priv, priv.Public().(ed25519.PublicKey)
}

func hbSignBoot(priv ed25519.PrivateKey, kid, path string, body []byte) string {
	sig := ed25519.Sign(priv, Digest(http.MethodPost, path, body))
	return "kid=" + kid + ",sig=" + base64.RawURLEncoding.EncodeToString(sig)
}

func buildSignedPolicy(
	t *testing.T, priv ed25519.PrivateKey, kid string, issuedAt int64,
	heartbeatEnabled, typedRecords bool, rules *routingsnapshot.EdgeHeartbeats,
) (*routingsnapshot.EdgePolicy, routingsnapshot.PolicyClaims, []byte) {
	t.Helper()
	pol := routingsnapshot.EdgePolicy{
		V:                                 1,
		Kind:                              routingsnapshot.PolicyKind,
		Plane:                             routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		IssuedAt:                          issuedAt,
		RefreshAt:                         issuedAt + routingsnapshot.PolicyRefreshSeconds,
		NotAfter:                          issuedAt + routingsnapshot.PolicyLifetimeSeconds,
		AcceptedImageDigests:              []string{},
		StageD:                            routingsnapshot.StageDSetting{EligibilityEnabled: true, HeartbeatEnabled: heartbeatEnabled, PilotWorkspaces: []string{}},
		FastpathPilotEnabled:              true,
		FastpathPilotWorkspaces:           []string{"ws-made-up"},
		FastpathPilotRegions:              []string{"us-central1"},
		GatewayAuthorizeMaxInFlightPerKey: 4,
		AsyncSettleShadowWorkspaces:       []string{},
		ConfiguredRegions:                 []string{"us-central1"},
		PrimaryRegion:                     "us-central1",
		InternalModels:                    []string{},
		AsyncSettle: &routingsnapshot.AsyncSettle{
			AdmissionEnabled: false, TicketAuthority: false, TypedRecords: typedRecords,
		},
		FastpathEdgeHeartbeats: rules,
	}
	polRaw, err := json.Marshal(pol)
	if err != nil {
		t.Fatal(err)
	}
	polTree, err := pyjson.Decode(polRaw)
	if err != nil {
		t.Fatal(err)
	}
	polBody, err := pyjson.Canonical(polTree)
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := routingsnapshot.ParseEdgePolicy(polBody)
	if err != nil {
		t.Fatalf("ParseEdgePolicy: %v\n%s", err, polBody)
	}
	b64url := base64.RawURLEncoding.EncodeToString
	sum := sha256.Sum256(polBody)
	hdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, kid, routingsnapshot.PolicyTyp)
	claims := routingsnapshot.PolicyClaims{
		Aud: SnapshotAudience, Iss: SnapshotIssuer, IssuedAt: pol.IssuedAt, NotAfter: pol.NotAfter,
		Plane: pol.Plane, SHA256: hex.EncodeToString(sum[:]), Size: int64(len(polBody)), V: 1,
	}
	claimsBytes, err := json.Marshal(claims)
	if err != nil {
		t.Fatal(err)
	}
	signing := b64url([]byte(hdr)) + "." + b64url(claimsBytes)
	manifest := signing + "." + b64url(ed25519.Sign(priv, []byte(signing)))
	pubBody, err := json.Marshal(map[string]any{
		"v": 1, "kind": "tr-edge-policy-publication", "manifest": manifest,
		"body": base64.StdEncoding.EncodeToString(polBody),
	})
	if err != nil {
		t.Fatal(err)
	}
	return parsed, claims, pubBody
}

func buildSignedSnapshot(
	t *testing.T, priv ed25519.PrivateKey, kid string, compiledAt int64, eps []hbCatalogEndpoint,
) (*routingsnapshot.Snapshot, routingsnapshot.Claims, []byte) {
	t.Helper()
	notAfter := compiledAt + 3600
	bv := true
	seenProv := map[string]bool{}
	seenModel := map[string]bool{}
	providers := []routingsnapshot.Provider{}
	models := []routingsnapshot.Model{}
	endpoints := make([]routingsnapshot.Endpoint, 0, len(eps))
	for _, ep := range eps {
		if !seenProv[ep.Provider] {
			seenProv[ep.Provider] = true
			providers = append(providers, routingsnapshot.Provider{
				Slug: ep.Provider, Name: ep.Provider, BYOKStorageSlugs: []string{},
			})
		}
		if !seenModel[ep.ModelID] {
			seenModel[ep.ModelID] = true
			models = append(models, routingsnapshot.Model{
				ID: ep.ModelID, Provider: ep.Provider, SupportsChat: true,
			})
		}
		endpoints = append(endpoints, routingsnapshot.Endpoint{
			ID: ep.ID, ModelID: ep.ModelID, Provider: ep.Provider, UsageType: "Credits",
			UpstreamModel: ep.ModelID, SupportedParameters: []string{}, InputModalities: []string{"text"},
			Privacy:        routingsnapshot.Privacy{Meets: []int64{}},
			GatewayRegions: routingsnapshot.GatewayRegions{Deny: []string{}},
			Epochs: []routingsnapshot.Epoch{{
				StartsAt: compiledAt, BillingValid: &bv,
				Price: routingsnapshot.Price{
					EndpointID: ep.ID, PriceHistoryVersion: 1, Tiers: []routingsnapshot.Tier{},
					Rounding: "half_up_per_million",
				},
			}},
			Response: routingsnapshot.EndpointResponse{
				InferenceLocation: routingsnapshot.InferenceLocation{
					AdvertisedRegions: []string{}, ProviderDeclaredLocations: []string{},
				},
			},
		})
	}
	slices.SortFunc(providers, func(a, b routingsnapshot.Provider) int { return strings.Compare(a.Slug, b.Slug) })
	slices.SortFunc(models, func(a, b routingsnapshot.Model) int { return strings.Compare(a.ID, b.ID) })
	slices.SortFunc(endpoints, func(a, b routingsnapshot.Endpoint) int { return strings.Compare(a.ID, b.ID) })
	snap := routingsnapshot.Snapshot{
		V: 3, Kind: "tr-routing-snapshot", CompiledAt: compiledAt, NotAfter: notAfter,
		EpochSeconds: 3600, SourceRevision: "hb-test-rev", Plane: routingsnapshot.Plane{Cloud: "gcp", Region: "us-central1"},
		Settings: routingsnapshot.Settings{
			Regions: []string{"us-central1"}, PrimaryRegion: "us-central1",
			RegionPayload: []routingsnapshot.RegionEntry{{
				ID: "us-central1", Name: "us-central1", Primary: true, Enabled: true, APIBaseURL: "https://api.example.com",
			}},
			StageD:                 routingsnapshot.StageDSetting{PilotWorkspaces: []string{}},
			RequestRecordWriteMode: "typed",
		},
		Providers: providers, Models: models, Endpoints: endpoints,
		Aliases: routingsnapshot.Aliases{
			RouterPrefixRewrites: []routingsnapshot.PrefixRewrite{}, RouterBaseRewrites: map[string]string{},
			AliasTargets: map[string]string{}, DatedSuffixPattern: `-\d{4}-\d{2}-\d{2}$`,
			VariantSuffixes: []routingsnapshot.VariantSuffix{}, ProviderAliases: map[string]string{},
			ProviderGroupAliases: map[string][]string{}, RouterProviderSlugs: []string{}, PrivacyTiers: map[string]int64{},
		},
		Parameters: routingsnapshot.Parameters{
			CapabilityRequired: map[string][]string{}, Aliases: map[string][]string{}, RouteDeclared: [][]string{},
		},
		RequestedModels: []routingsnapshot.RequestedModel{}, DecisionChains: map[string][]string{},
		Ranking: routingsnapshot.Ranking{
			Default: map[string]int64{}, Latency: map[string]int64{}, Throughput: map[string]int64{},
			PrepaidMinRank: map[string]int64{}, ModelProviderPreference: map[string]map[string]int64{},
			ModelWorkload: routingsnapshot.ModelWorkloadRanking{Version: 1, Workloads: map[string]map[string]map[string]int64{}},
		},
		Fees: routingsnapshot.Fees{ReceiptRounding: "ceil_ratio", TokenRounding: "half_up_per_million"},
	}
	snapRaw, err := json.Marshal(snap)
	if err != nil {
		t.Fatal(err)
	}
	snapTree, err := pyjson.Decode(snapRaw)
	if err != nil {
		t.Fatal(err)
	}
	snapBody, err := pyjson.Dumps(snapTree, pyjson.Options{SortKeys: false, EnsureASCII: true})
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := routingsnapshot.Parse(snapBody)
	if err != nil {
		t.Fatalf("Parse snapshot: %v", err)
	}
	b64url := base64.RawURLEncoding.EncodeToString
	sum := sha256.Sum256(snapBody)
	hdr := fmt.Sprintf(`{"alg":"EdDSA","kid":%q,"typ":%q}`, kid, routingsnapshot.Typ)
	claims := routingsnapshot.Claims{
		Aud: SnapshotAudience, CompiledAt: compiledAt, Iss: SnapshotIssuer, NotAfter: notAfter,
		Plane: snap.Plane, SHA256: hex.EncodeToString(sum[:]), Size: int64(len(snapBody)),
		SourceRevision: "hb-test-rev", V: 3,
	}
	claimsBytes, err := json.Marshal(claims)
	if err != nil {
		t.Fatal(err)
	}
	signing := b64url([]byte(hdr)) + "." + b64url(claimsBytes)
	manifest := signing + "." + b64url(ed25519.Sign(priv, []byte(signing)))
	pubBody, err := json.Marshal(map[string]any{
		"v": 1, "kind": "tr-routing-snapshot-publication", "manifest": manifest,
		"body": base64.StdEncoding.EncodeToString(snapBody), "refresh_at": compiledAt + 3600,
	})
	if err != nil {
		t.Fatal(err)
	}
	return parsed, claims, pubBody
}

type hbRoundTripFunc func(*http.Request) (*http.Response, error)

func (f hbRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func newHeartbeatHarness(t *testing.T, opts hbOpts) *hbHarness {
	t.Helper()
	baseNow := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	priv, pub := hbBootKey(0x33)
	otherPrv, otherPub := hbBootKey(0x44)
	snapPrv, snapPub := hbBootKey(0x55)

	hbEnabled := true
	if opts.heartbeatEnabled != nil {
		hbEnabled = *opts.heartbeatEnabled
	}
	typedRecords := true
	if opts.typedRecords != nil {
		typedRecords = *opts.typedRecords
	}
	var rules *routingsnapshot.EdgeHeartbeats
	if !opts.noRules {
		rules = &routingsnapshot.EdgeHeartbeats{}
		if len(opts.answerWorkspaces) > 0 {
			ws := append([]string(nil), opts.answerWorkspaces...)
			rules.AnswerWorkspaces = &ws
		}
		if opts.answerPercent > 0 {
			p := int64(opts.answerPercent)
			rules.AnswerPercent = &p
		}
	}

	polIssued := baseNow.Unix() - 5
	if opts.policyExpired {
		polIssued = baseNow.Unix() - routingsnapshot.PolicyLifetimeSeconds - 10
	}
	snapCompiled := baseNow.Unix() - 60
	if opts.snapshotExpired {
		snapCompiled = baseNow.Unix() - 7200
	}

	eps := opts.endpoints
	if eps == nil {
		eps = []hbCatalogEndpoint{{
			ID: "openai/gpt-made-up@openai/prepaid", Provider: "openai", ModelID: "openai/gpt-made-up",
		}}
	}

	pol, polClaims, _ := buildSignedPolicy(t, snapPrv, "hb-snap-kid", polIssued, hbEnabled, typedRecords, rules)
	snap, snapClaims, _ := buildSignedSnapshot(t, snapPrv, "hb-snap-kid", snapCompiled, eps)

	h := &hbHarness{
		t:    t,
		now:  baseNow,
		rows: &hbFakeRows{by: map[string]store.SettleRow{}},
		boots: &hbFakeBoots{by: map[string]Boot{
			"boot-made-up": {
				Kid: "boot-made-up", PublicKey: pub, Verified: true,
				ImageDigest: "sha256:" + strings.Repeat("1", 64), DeclaresUsageHeartbeat: true,
			},
			"boot-made-up-other": {
				Kid: "boot-made-up-other", PublicKey: otherPub, Verified: true,
				ImageDigest: "sha256:" + strings.Repeat("1", 64), DeclaresUsageHeartbeat: true,
			},
		}},
		logs:     &logLines{},
		endedCh:  make(chan hbEndEvent, 64),
		priv:     priv,
		bootKid:  "boot-made-up",
		otherPrv: otherPrv,
		otherKid: "boot-made-up-other",
		snapPrv:  snapPrv,
		snapPub:  snapPub,
		snapKid:  "hb-snap-kid",
	}
	h.upHandle = func(w http.ResponseWriter, _ *http.Request, _ []byte) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"accepted":true,"seq":1,"expires_at_ms":1791979500000,"cap_micro":1000,"running_micro":120}`))
	}

	upstream, err := url.Parse("http://upstream.internal")
	if err != nil {
		t.Fatal(err)
	}
	snapURL, _ := url.Parse("http://upstream.internal/internal/fastpath/routing-snapshot")
	polURL, _ := url.Parse("http://upstream.internal/internal/fastpath/edge-policy")
	trusted := []SnapshotKey{{Kid: "hb-snap-kid", PublicKey: snapPub}}
	transport := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
		var body []byte
		if r.Body != nil {
			var err error
			body, err = io.ReadAll(r.Body)
			_ = r.Body.Close()
			if err != nil {
				return nil, err
			}
		}
		h.upMu.Lock()
		h.upSaw = append(h.upSaw, hbSeenRequest{
			method:  r.Method,
			path:    r.URL.Path,
			headers: r.Header.Clone(),
			body:    body,
		})
		handler := h.upHandle
		h.upMu.Unlock()
		rec := httptest.NewRecorder()
		handler(rec, r, body)
		resp := rec.Result()
		resp.Request = r
		return resp, nil
	})

	var rt http.RoundTripper = transport
	if opts.transport != nil {
		rt = opts.transport
	}
	holder := opts.holder
	if holder == nil && opts.admitter != nil {
		holder = &LateAdmitter{}
	}
	if opts.admitter != nil {
		holder.Bind(opts.admitter)
	}
	cfg := Config{
		Token:     hbTestToken,
		Upstream:  upstream,
		Boots:     h.boots,
		Clock:     h.clock,
		Transport: rt,
		Logf:      h.logs.logf,
		Admitter:  holder,
		Snapshot: SnapshotConfig{
			URL:      snapURL,
			Keys:     trusted,
			Plane:    "gcp/us-central1",
			Interval: time.Hour,
		},
		Policy: PolicyConfig{
			URL:      polURL,
			Keys:     trusted,
			Plane:    "gcp/us-central1",
			Interval: time.Hour,
		},
		ShadowEvery: time.Minute,
	}
	if !opts.nilHeartbeats {
		logDiff := opts.logDiff
		if logDiff == nil {
			logDiff = func(line string) {
				h.diffMu.Lock()
				h.diffs = append(h.diffs, "<3>"+line)
				h.diffMu.Unlock()
			}
		}
		cfg.Heartbeats = &HeartbeatConfig{
			Rows:       h.rows,
			AtOnce:     opts.atOnce,
			ReadWithin: opts.readWithin,
			CacheSize:  opts.cacheSize,
			LogDiff:    logDiff,
		}
	}
	e, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// Seed policy and snapshot directly so tests do not wait on initial polls.
	e.policy.current.Store(&heldPolicy{policy: pol, claims: polClaims})
	e.poller.current.Store(hold(snap, snapClaims))
	if e.heartbeats != nil {
		words := heartbeatWords(t)
		e.heartbeats.ended = func(number int64, authID string, seq int64, end, diffClass string) {
			if !slices.Contains(words.Totals, end) {
				t.Errorf("%s ended as %q, which the readers of the counts do not know", authID, end)
			}
			// A class is what pages, so an end has one if, and only if, it is a difference.
			_, notTheRules := words.OwnerDiffClasses[end]
			if differs := end == "differs" || notTheRules; differs != (diffClass != "") {
				t.Errorf("%s of %s has the class %q", end, authID, diffClass)
			} else if differs {
				h.classes.Add(1)
			}
			h.endedCh <- hbEndEvent{number: number, authID: authID, seq: seq, end: end, diffClass: diffClass}
		}
	}
	h.edge = e
	if e.heartbeats != nil {
		t.Cleanup(func() { // no minute has a class that is none of its ends'
			e.heartbeats.flush(false)
			var counted int64
			lines := parsedLines(t, h.logs)
			if len(lines) == 0 {
				return // the test has a log of its own
			}
			for _, line := range lines {
				for _, n := range line.ByName["diffs"] {
					counted += n
				}
			}
			if had := h.classes.Load(); counted != had {
				t.Errorf("the minutes count %d differences, and %d ends had a class", counted, had)
			}
		})
	}
	t.Cleanup(e.FlushPasses)
	if opts.startRun {
		ctx, cancel := context.WithCancel(context.Background())
		h.cancel = cancel
		h.runDone = make(chan struct{})
		go func() {
			defer close(h.runDone)
			e.heartbeats.run(ctx)
		}()
	}
	return h
}

func (h *hbHarness) clock() time.Time {
	h.nowMu.Lock()
	defer h.nowMu.Unlock()
	return h.now
}

func (h *hbHarness) advance(d time.Duration) {
	h.nowMu.Lock()
	h.now = h.now.Add(d)
	h.nowMu.Unlock()
}

func (h *hbHarness) stopRun() {
	if h.cancel != nil {
		h.cancel()
		<-h.runDone
		h.cancel = nil
	}
}

func (h *hbHarness) diffLines() []string {
	if h.edge != nil && h.edge.heartbeats != nil {
		h.edge.heartbeats.waitLines(context.Background())
	}
	h.diffMu.Lock()
	defer h.diffMu.Unlock()
	return append([]string(nil), h.diffs...)
}

func (h *hbHarness) setUpstream(fn func(w http.ResponseWriter, r *http.Request, body []byte)) {
	h.upMu.Lock()
	h.upHandle = fn
	h.upMu.Unlock()
}

func (h *hbHarness) lastUpstream() hbSeenRequest {
	h.upMu.Lock()
	defer h.upMu.Unlock()
	if len(h.upSaw) == 0 {
		h.t.Fatal("upstream saw no requests")
	}
	return h.upSaw[len(h.upSaw)-1]
}

func (h *hbHarness) upstreamCount() int {
	h.upMu.Lock()
	defer h.upMu.Unlock()
	return len(h.upSaw)
}

func (h *hbHarness) send(path, body string, headers map[string][]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+path, strings.NewReader(body))
	req.Header.Set(TokenHeader, hbTestToken)
	req.Header.Set("Content-Type", "application/json")
	for k, vals := range headers {
		for _, v := range vals {
			req.Header.Add(k, v)
		}
	}
	rec := httptest.NewRecorder()
	h.edge.ServeHTTP(rec, req)
	return rec
}

func (h *hbHarness) sendSigned(body string, extraHeaders ...map[string][]string) *httptest.ResponseRecorder {
	hdrs := map[string][]string{
		BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))},
	}
	for _, m := range extraHeaders {
		for k, v := range m {
			hdrs[k] = v
		}
	}
	return h.send(heartbeatPath, body, hdrs)
}

func (h *hbHarness) waitEnd() hbEndEvent {
	h.t.Helper()
	return <-h.endedCh
}

func (h *hbHarness) waitInflight() {
	h.t.Helper()
	if h.edge != nil && h.edge.heartbeats != nil {
		h.edge.heartbeats.inflight.Wait()
	}
}

func pythonAcceptBody(seq, capMicro int64, runningMicro string) string {
	return fmt.Sprintf(`{"accepted":true,"seq":%d,"expires_at_ms":1791979500000,"cap_micro":%d,"running_micro":%s}`,
		seq, capMicro, runningMicro)
}

func pythonRefusalBody(status int, reason string) string {
	switch {
	case status == http.StatusServiceUnavailable && reason == edgeheartbeat.ReasonHeartbeatsDisabled:
		return `{"error":{"code":503,"message":"Stage D heartbeats are disabled","source":"router","type":"service_unavailable"}}`
	case status == http.StatusBadRequest && reason == edgeheartbeat.ReasonBadStartedAt:
		return `{"error":{"code":400,"message":"started_at_ms is invalid","source":"router","type":"bad_request"}}`
	case status == http.StatusBadRequest && reason == edgeheartbeat.ReasonBadUsage:
		return `{"error":{"code":400,"message":"usage is too large","source":"router","type":"bad_request"}}`
	default:
		return fmt.Sprintf(`{"error":{"code":%d,"message":"refused","reason":%q,"source":"router","type":"heartbeat_rejected"}}`,
			status, reason)
	}
}

func pythonOwnerRetryBody() string {
	return `{"error":{"code":503,"message":"Stage D heartbeat owner unavailable; retry","source":"router","type":"service_unavailable"}}`
}

// TestHeartbeatSwitchedOffAndNeverAnswers holds the step-13 dormancy guarantee:
// with Heartbeats nil, or with fastpath_edge_heartbeats absent from the signed
// policy, or with an expired policy, no row is read and requests pass to Python
// unchanged; and even when fastpath_edge_heartbeats names answer_workspaces and
// answer_percent=100, step 13 STILL never answers and always forwards unchanged.
func TestHeartbeatSwitchedOffAndNeverAnswers(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	t.Run("heartbeats_config_nil_unchanged", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{nilHeartbeats: true})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-nil")
				_, _ = w.Write([]byte(pyBody))
			})
			rec := h.sendSigned(vec.RequestBody)
			if rec.Code != http.StatusOK || rec.Body.String() != pyBody || rec.Header().Get("X-Upstream-Marker") != "py-nil" {
				t.Fatalf("unexpected response: code=%d hdr=%v body=%s", rec.Code, rec.Header(), rec.Body.String())
			}
			if h.rows.totalReads() != 0 {
				t.Fatalf("expected 0 row reads when Config.Heartbeats is nil, got %d", h.rows.totalReads())
			}
			if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Verified) {
				t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Verified)
			}
		})
	})

	t.Run("policy_member_absent_passes_no_rules_zero_row_reads", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{noRules: true})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-off")
				_, _ = w.Write([]byte(pyBody))
			})
			rec := h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.no_rules" {
				t.Fatalf("end=%q, want passed.no_rules", ev.end)
			}
			if rec.Code != http.StatusOK || rec.Body.String() != pyBody || rec.Header().Get("X-Upstream-Marker") != "py-off" {
				t.Fatalf("response changed when switched off: code=%d body=%s", rec.Code, rec.Body.String())
			}
			if h.rows.totalReads() != 0 {
				t.Fatalf("expected 0 row reads when switched off, got %d", h.rows.totalReads())
			}
			if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Verified) {
				t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Verified)
			}
		})
	})

	t.Run("policy_expired_passes_no_rules_zero_row_reads", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{policyExpired: true})
			h.rows.by[row.AuthorizationID] = row
			rec := h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || h.rows.totalReads() != 0 {
				t.Fatalf("expired policy: ev=%+v code=%d reads=%d", ev, rec.Code, h.rows.totalReads())
			}
		})
	})

	t.Run("answer_controls_present_still_never_answers_only_compares", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{"ws-made-up"},
				answerPercent:    100,
			})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-answered")
				_, _ = w.Write([]byte(pyBody))
			})
			rec := h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "same" || ev.diffClass != "" {
				t.Fatalf("expected same comparison, got %+v", ev)
			}
			if rec.Code != http.StatusOK || rec.Body.String() != pyBody || rec.Header().Get("X-Upstream-Marker") != "py-answered" {
				t.Fatalf("edge must not answer in step 13: code=%d hdr=%v body=%s", rec.Code, rec.Header(), rec.Body.String())
			}
			if len(h.diffLines()) != 0 {
				t.Fatalf("unexpected diff lines: %v", h.diffLines())
			}
		})
	})

	t.Run("versioned_path_and_missing_token_not_intercepted", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[row.AuthorizationID] = row
			rec1 := h.send("/v1"+heartbeatPath, vec.RequestBody, nil)
			if rec1.Code != http.StatusOK {
				t.Fatalf("versioned path code=%d", rec1.Code)
			}
			reqNoTok := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
			rec2 := httptest.NewRecorder()
			h.edge.ServeHTTP(rec2, reqNoTok)
			if rec2.Code != http.StatusOK {
				t.Fatalf("no-token path code=%d", rec2.Code)
			}
			synctest.Wait()
			if h.rows.totalReads() != 0 {
				t.Fatalf("expected 0 row reads for versioned/unauthenticated paths, got %d", h.rows.totalReads())
			}
			select {
			case ev := <-h.endedCh:
				t.Fatalf("unexpected heartbeat end event: %+v", ev)
			default:
			}
		})
	})
}

// TestHeartbeatAllVerdictVectorsThroughEdge runs every golden verdict vector
// end to end through Edge.ServeHTTP against a simulated Python handler and
// verifies exact pass-through plus zero differences.
func TestHeartbeatAllVerdictVectorsThroughEdge(t *testing.T) {
	vectors := heartbeatVectors(t)
	for _, vc := range vectors {
		t.Run(vc.Name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				hbEnabled := vc.HeartbeatEnabled
				typedRecs := vc.TypedRecords
				h := newHeartbeatHarness(t, hbOpts{
					heartbeatEnabled: &hbEnabled,
					typedRecords:     &typedRecs,
					endpoints:        vc.CatalogEndpoints,
				})
				if vc.RowFound && vc.Row != nil {
					row := vc.Row.toSettleRow(t)
					h.rows.by[row.AuthorizationID] = row
				}
				var hdrs map[string][]string
				switch vc.Boot.State {
				case "verified":
					if vc.Boot.Kid == h.otherKid {
						hdrs = map[string][]string{BootHeader: {hbSignBoot(h.otherPrv, h.otherKid, heartbeatPath, []byte(vc.RequestBody))}}
					} else {
						hdrs = map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vc.RequestBody))}}
					}
				case "absent":
					hdrs = map[string][]string{}
				case "invalid":
					switch vc.Name {
					case "refuse_boot_repeated":
						sig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vc.RequestBody))
						hdrs = map[string][]string{BootHeader: {sig, sig}}
					case "refuse_boot_malformed":
						hdrs = map[string][]string{BootHeader: {"not-a-boot-header"}}
					case "refuse_boot_unknown_boot":
						h.boots.by = map[string]Boot{}
						hdrs = map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vc.RequestBody))}}
					case "refuse_boot_unverified_boot":
						b := h.boots.by[h.bootKid]
						b.Verified = false
						h.boots.by[h.bootKid] = b
						hdrs = map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vc.RequestBody))}}
					default:
						// bad_signature: signed with other key under primary kid
						hdrs = map[string][]string{BootHeader: {hbSignBoot(h.otherPrv, h.bootKid, heartbeatPath, []byte(vc.RequestBody))}}
					}
				}

				var wantStatus int
				var wantBody string
				var wantBy string
				if vc.Expect.Accepted {
					wantStatus = http.StatusOK
					wantBody = pythonAcceptBody(vc.Expect.Seq, vc.Expect.CapMicro, vc.Expect.RunningMicro.String())
				} else {
					wantStatus = vc.Expect.Status
					wantBody = pythonRefusalBody(vc.Expect.Status, vc.Expect.Reason)
					wantBy = vc.Expect.RefusalBy
				}
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					if wantBy != "" {
						w.Header().Set(heartbeatRefusalByHeader, wantBy)
					}
					w.WriteHeader(wantStatus)
					_, _ = w.Write([]byte(wantBody))
				})

				rec := h.send(heartbeatPath, vc.RequestBody, hdrs)
				ev := h.waitEnd()
				if rec.Code != wantStatus || rec.Body.String() != wantBody {
					t.Fatalf("passthrough mismatch: got %d %s, want %d %s", rec.Code, rec.Body.String(), wantStatus, wantBody)
				}
				if ev.end != "same" || ev.diffClass != "" {
					t.Fatalf("end=%q diff=%q (diffs=%v), want same", ev.end, ev.diffClass, h.diffLines())
				}
				if len(h.diffLines()) != 0 {
					t.Fatalf("unexpected diff lines: %v", h.diffLines())
				}
				if vc.Name == "refuse_heartbeats_disabled" && h.rows.totalReads() != 0 {
					t.Fatalf("heartbeats_disabled read Spanner %d times, want 0", h.rows.totalReads())
				}
			})
		})
	}
}

// TestHeartbeatComparisonClasses holds every comparison outcome class:
// same (including gzipped responses and clamped overruns), every differs class,
// owner_refused apart, owner_retry apart, unanswered, and gap.body.
func TestHeartbeatComparisonClasses(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	clampedVec := heartbeatVectorNamed(t, "accept_prompt_overrun_clamped_to_cap")
	refuseVec := heartbeatVectorNamed(t, "refuse_charge_over_cap_without_prompt_overrun")

	t.Run("gzip_response_compares_same", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			row := clampedVec.Row.toSettleRow(t)
			h.rows.by[row.AuthorizationID] = row
			plain := pythonAcceptBody(clampedVec.Expect.Seq, clampedVec.Expect.CapMicro, clampedVec.Expect.RunningMicro.String())
			var gz bytes.Buffer
			zw := gzip.NewWriter(&gz)
			_, _ = zw.Write([]byte(plain))
			_ = zw.Close()
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Content-Encoding", "gzip")
				_, _ = w.Write(gz.Bytes())
			})
			rec := h.sendSigned(clampedVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "same" || rec.Header().Get("Content-Encoding") != "gzip" || !bytes.Equal(rec.Body.Bytes(), gz.Bytes()) {
				t.Fatalf("gzip compare: ev=%+v code=%d", ev, rec.Code)
			}
		})
	})

	diffCases := []struct {
		name      string
		vec       hbVerdictCase
		status    int
		refusalBy string
		body      string
		wantDiff  string
	}{
		{
			name:      "accept_vs_refuse",
			vec:       acceptVec,
			status:    http.StatusConflict,
			refusalBy: "python",
			body:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonUsageExceedsCap),
			wantDiff:  hbDiffAcceptVsRefuse,
		},
		{
			name:     "refuse_vs_accept",
			vec:      refuseVec,
			status:   http.StatusOK,
			body:     pythonAcceptBody(1, 200, "202"),
			wantDiff: hbDiffRefuseVsAccept,
		},
		{
			name:      "refusal_status",
			vec:       refuseVec,
			status:    http.StatusBadRequest,
			refusalBy: "python",
			body:      pythonRefusalBody(http.StatusBadRequest, edgeheartbeat.ReasonUsageExceedsCap),
			wantDiff:  hbDiffRefusalStatus,
		},
		{
			name:      "refusal_reason",
			vec:       refuseVec,
			status:    http.StatusConflict,
			refusalBy: "python",
			body:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonEndpointMismatch),
			wantDiff:  hbDiffRefusalReason,
		},
		{
			name:     "seq",
			vec:      acceptVec,
			status:   http.StatusOK,
			body:     pythonAcceptBody(2, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String()),
			wantDiff: hbDiffSeq,
		},
		{
			name:     "cap_micro",
			vec:      acceptVec,
			status:   http.StatusOK,
			body:     pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro+1, acceptVec.Expect.RunningMicro.String()),
			wantDiff: hbDiffCapMicro,
		},
		{
			name:     "running_micro",
			vec:      acceptVec,
			status:   http.StatusOK,
			body:     pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, strconv.FormatInt(151, 10)),
			wantDiff: hbDiffRunningMicro,
		},
		{
			name:     "answer_body_malformed_200",
			vec:      acceptVec,
			status:   http.StatusOK,
			body:     `{"accepted":false}`,
			wantDiff: hbDiffAnswerBody,
		},
		{
			name:      "answer_body_bad_refusal_by",
			vec:       acceptVec,
			status:    http.StatusConflict,
			refusalBy: "unknown",
			body:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonUsageExceedsCap),
			wantDiff:  hbDiffAnswerBody,
		},
		{
			name:      "answer_body_owner_on_400",
			vec:       acceptVec,
			status:    http.StatusBadRequest,
			refusalBy: "owner",
			body:      pythonRefusalBody(http.StatusBadRequest, edgeheartbeat.ReasonBadUsage),
			wantDiff:  hbDiffAnswerBody,
		},
	}

	for _, tc := range diffCases {
		t.Run("diff_"+tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newHeartbeatHarness(t, hbOpts{})
				row := tc.vec.Row.toSettleRow(t)
				h.rows.by[row.AuthorizationID] = row
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					if tc.refusalBy != "" {
						w.Header().Set(heartbeatRefusalByHeader, tc.refusalBy)
					}
					w.WriteHeader(tc.status)
					_, _ = w.Write([]byte(tc.body))
				})
				h.sendSigned(tc.vec.RequestBody)
				ev := h.waitEnd()
				if ev.end != "differs" || ev.diffClass != tc.wantDiff {
					t.Fatalf("got end=%q diff=%q, want differs/%s", ev.end, ev.diffClass, tc.wantDiff)
				}
				diffs := h.diffLines()
				if len(diffs) != 1 || !strings.HasPrefix(diffs[0], hbDiffPref) || !strings.Contains(diffs[0], "what="+tc.wantDiff+" ") {
					t.Fatalf("unexpected diff lines: %v", diffs)
				}
			})
		})
	}

	t.Run("clamped_running_comparison_class", func(t *testing.T) {
		v := edgeheartbeat.Verdict{
			Accepted:       true,
			Status:         http.StatusOK,
			Seq:            1,
			CapMicro:       200,
			RunningMicro:   big.NewInt(500),
			ClampedRunning: 500, // corrupted clamp (want 200)
		}
		py := pyHBAnswer{
			kind:         pyHBAccept,
			status:       http.StatusOK,
			seq:          1,
			capMicro:     200,
			runningMicro: big.NewInt(500),
		}
		if got := compareAccepted(v, py); got != hbDiffClampedRunning {
			t.Fatalf("compareAccepted = %q, want %q", got, hbDiffClampedRunning)
		}
		v.ClampedRunning = 200
		if got := compareAccepted(v, py); got != "" {
			t.Fatalf("compareAccepted valid clamp = %q, want empty", got)
		}
	})

	t.Run("owner_refused_counted_apart_not_compared", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			row := acceptVec.Row.toSettleRow(t)
			h.rows.by[row.AuthorizationID] = row
			for _, ownerReason := range []string{"stale_seq", "endpoint_mismatch", "usage_regression", "already_terminal"} {
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set(heartbeatRefusalByHeader, "owner")
					w.WriteHeader(http.StatusConflict)
					_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, ownerReason)))
				})
				h.sendSigned(acceptVec.RequestBody)
				ev := h.waitEnd()
				if ev.end != "owner_refused" || ev.diffClass != "" {
					t.Fatalf("owner reason %s: got %+v, want owner_refused", ownerReason, ev)
				}
			}
			// Even if the edge refused (e.g., settled row read after Python
			// asked the owner), an owner refusal is counted apart, never compared.
			settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
			settledRow := settledVec.Row.toSettleRow(t)
			h.rows.by[settledRow.AuthorizationID] = settledRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(settledVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "owner_refused" || len(h.diffLines()) != 0 {
				t.Fatalf("settled+owner refusal: ev=%+v diffs=%v", ev, h.diffLines())
			}
			h.edge.WaitHeartbeats(context.Background())
			h.logs.mu.Lock()
			for _, l := range h.logs.lines {
				if strings.Contains(l, "fastpath.heartbeat_apart") {
					t.Fatalf("unexpected per-heartbeat apart line: %s", l)
				}
			}
			var foundTotals bool
			for _, l := range h.logs.lines {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, `"owner_refused":5`) {
					foundTotals = true
				}
			}
			h.logs.mu.Unlock()
			if !foundTotals {
				t.Fatalf("expected owner_refused=5 on totals line: %v", h.logs.lines)
			}
		})
	})

	t.Run("retry_and_owner_retry_and_unanswered_and_gap_body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			row := acceptVec.Row.toSettleRow(t)
			h.rows.by[row.AuthorizationID] = row

			// 1a. 503 retry without owner header is counted as retry, not owner_retry.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "retry" {
				t.Fatalf("retry without owner header: got %+v, want retry", ev)
			}

			// 1b. 503 retry with X-TR-Heartbeat-Refusal-By: owner is counted as owner_retry.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Retry-After", "1")
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_retry" {
				t.Fatalf("owner_retry with owner header: got %+v, want owner_retry", ev)
			}

			// 2. unanswered (500 internal error)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusInternalServerError)
				_, _ = w.Write([]byte(`internal error`))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "unanswered" {
				t.Fatalf("unanswered 500: got %+v", ev)
			}

			// 3. gap.body: lax JSON that Go rejects (seq as string) yet Python accepts 200
			laxBody := strings.Replace(acceptVec.RequestBody, `"seq":1`, `"seq":"1"`, 1)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(pythonAcceptBody(1, 200, "150")))
			})
			h.sendSigned(laxBody)
			if ev := h.waitEnd(); ev.end != "gap.body" {
				t.Fatalf("gap.body: got %+v", ev)
			}
			if len(h.diffLines()) != 0 {
				t.Fatalf("unexpected diff lines: %v", h.diffLines())
			}
		})
	})
}

// TestHeartbeatPassThroughCauses verifies every cause where the edge cannot
// check boot, row, body, or snapshot passes through and counts by cause without
// logging a difference.
func TestHeartbeatPassThroughCauses(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := acceptVec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())

	t.Run("passed_body_on_python_422", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusUnprocessableEntity)
				_, _ = w.Write([]byte(`{"detail":"invalid"}`))
			})
			h.sendSigned("{not valid json")
			ev := h.waitEnd()
			if ev.end != "passed.body" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
		})
	})

	t.Run("passed_not_marked", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			settleOnly := baseRow
			settleOnly.LeaseMark = spanner.NullString{StringVal: "settle", Valid: true}
			settleOnly.Payload = spanner.NullString{
				StringVal: strings.Replace(baseRow.Payload.StringVal, `"lease_mark":"settle,hb"`, `"lease_mark":"settle"`, 1),
				Valid:     true,
			}
			h.rows.by[baseRow.AuthorizationID] = settleOnly
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.not_marked" || len(h.diffLines()) != 0 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("got %+v diffs=%v cache=%d", ev, h.diffLines(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("passed_boot_unread", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			h.boots.err = errors.New("spanner boot read failed")
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.boot_unread" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
			// Request streamed ahead of boot verification, so proxy sent Unchecked.
			if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Unchecked) {
				t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Unchecked)
			}
		})
	})

	t.Run("passed_boot_unchecked", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			hp := h.edge.heldPolicy()
			hs := h.edge.heldSnapshot()
			slot := h.edge.heartbeats.acquireSlot()
			req := h.edge.heartbeats.beginRequest()
			job := &heartbeatJob{
				ctx:            context.Background(),
				body:           []byte(acceptVec.RequestBody),
				policy:         hp,
				pol:            hp.policy,
				snapshot:       hs,
				seenPrechecked: true,
				seen:           BootSeen{Verdict: Unchecked},
				traceID:        "-",
				req:            req,
				slot:           slot,
				answer:         make(chan heartbeatAnswer, 1),
			}
			job.deliver(heartbeatAnswer{status: http.StatusOK, body: []byte(okBody), complete: true})
			go h.edge.heartbeats.compare(job)
			ev := h.waitEnd()
			if ev.end != "passed.boot_unchecked" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
		})
	})

	t.Run("passed_row_unread", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.err = errors.New("spanner unavailable")
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.row_unread" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
		})
	})

	t.Run("passed_row_unreadable", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			bad := baseRow
			bad.Payload = spanner.NullString{StringVal: "{corrupt", Valid: true}
			h.rows.by[baseRow.AuthorizationID] = bad
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"error":{"code":503,"message":"unreadable","source":"router","type":"service_unavailable"}}`))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.row_unreadable" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
		})
	})

	t.Run("passed_no_snapshot", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{snapshotExpired: true})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.no_snapshot" || len(h.diffLines()) != 0 {
				t.Fatalf("got %+v diffs=%v", ev, h.diffLines())
			}
		})
	})

	t.Run("row_changed_vs_open_diff", func(t *testing.T) {
		settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
		settledBase := settledVec.Row.toSettleRow(t)
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			// First heartbeat warms the cache.
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("warm cache: got %+v", ev)
			}
			// Now row is STILL open in Spanner, yet Python wrongly says 409 already_terminal (by=python) -> real diff!
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" || ev.diffClass != hbDiffAcceptVsRefuse {
				t.Fatalf("still-open row should differ: got %+v", ev)
			}

			// Re-warm cache, then genuinely settle the row in Spanner with a valid settled row -> row_changed!
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("re-warm cache: got %+v", ev)
			}
			h.rows.by[baseRow.AuthorizationID] = cloneSettledVectorRowWithID(t, settledBase, baseRow.AuthorizationID)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "row_changed" {
				t.Fatalf("genuinely settled cached row: got %+v, want row_changed", ev)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cache must have forgotten settled row, len=%d", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("failed_busy_when_slots_full", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{atOnce: 1})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			// Occupy the single comparison slot.
			slot := h.edge.heartbeats.acquireSlot()
			if slot == nil {
				t.Fatal("failed to acquire slot")
			}
			defer slot.release()
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			rec := h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if rec.Code != http.StatusOK || ev.end != "failed.busy" || h.rows.totalReads() != 0 {
				t.Fatalf("busy: code=%d ev=%+v reads=%d", rec.Code, ev, h.rows.totalReads())
			}
		})
	})

	t.Run("failed_body_over_max_declared_length", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`too large`))
			})
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader("{}"))
			req.ContentLength = maxBody + 1
			req.Header.Set(TokenHeader, hbTestToken)
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			ev := h.waitEnd()
			if rec.Code != http.StatusRequestEntityTooLarge || ev.end != "failed.body" {
				t.Fatalf("oversized body: code=%d ev=%+v", rec.Code, ev)
			}
		})
	})
}

func cloneVectorRowWithID(t *testing.T, base store.SettleRow, newID string) store.SettleRow {
	t.Helper()
	out := base
	out.AuthorizationID = newID
	out.Payload = spanner.NullString{
		StringVal: strings.Replace(base.Payload.StringVal, `"`+base.AuthorizationID+`"`, `"`+newID+`"`, 1),
		Valid:     true,
	}
	return out
}

func cloneVectorBodyWithID(baseBody, oldID, newID string, seq int) string {
	b := strings.Replace(baseBody, `"`+oldID+`"`, `"`+newID+`"`, 1)
	return strings.Replace(b, `"seq":1`, fmt.Sprintf(`"seq":%d`, seq), 1)
}

// TestHeartbeatRowCacheInvariants verifies:
//   - row is read once per stream on the node while open and within EOL;
//   - cache is bounded in size with LRU eviction;
//   - cache is bounded by the stream's fastpath_end_of_life;
//   - node forgets a stream's row when Python says finished (409 already_terminal,
//     404 unknown_authorization) or asks to retry (503 owner retry / 5xx);
//   - non-terminal owner refusal (409 stale_seq) does not evict;
//   - concurrent forget during an in-flight read prevents stale cache insertion.
func TestHeartbeatRowCacheInvariants(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := acceptVec.Row.toSettleRow(t)

	t.Run("read_once_per_stream_and_lru_size_bound", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{cacheSize: 2})
			rowA := cloneVectorRowWithID(t, baseRow, "gwa-cache-a")
			rowB := cloneVectorRowWithID(t, baseRow, "gwa-cache-b")
			rowC := cloneVectorRowWithID(t, baseRow, "gwa-cache-c")
			h.rows.by[rowA.AuthorizationID] = rowA
			h.rows.by[rowB.AuthorizationID] = rowB
			h.rows.by[rowC.AuthorizationID] = rowC

			var curSeq atomic.Int64
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(pythonAcceptBody(curSeq.Load(), acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())))
			})

			sendFor := func(id string, seq int) {
				curSeq.Store(int64(seq))
				body := cloneVectorBodyWithID(acceptVec.RequestBody, baseRow.AuthorizationID, id, seq)
				h.sendSigned(body)
				if ev := h.waitEnd(); ev.end != "same" {
					t.Fatalf("%s seq=%d: got %+v", id, seq, ev)
				}
			}

			// 3 heartbeats on A -> 1 Spanner read total.
			sendFor(rowA.AuthorizationID, 1)
			sendFor(rowA.AuthorizationID, 2)
			sendFor(rowA.AuthorizationID, 3)
			if got := h.rows.readCount(rowA.AuthorizationID); got != 1 {
				t.Fatalf("rowA reads=%d, want 1", got)
			}

			// Load B (cache=[B, A]), touch A (cache=[A, B]), load C (evicts B, cache=[C, A]).
			sendFor(rowB.AuthorizationID, 1)
			sendFor(rowA.AuthorizationID, 4)
			sendFor(rowC.AuthorizationID, 1)
			if h.edge.heartbeats.cache.len() != 2 {
				t.Fatalf("cache len=%d, want 2", h.edge.heartbeats.cache.len())
			}
			// A is still cached (still 1 read), B was evicted (re-reads -> 2).
			sendFor(rowA.AuthorizationID, 5)
			if got := h.rows.readCount(rowA.AuthorizationID); got != 1 {
				t.Fatalf("rowA reads after LRU promotion=%d, want 1", got)
			}
			sendFor(rowB.AuthorizationID, 2)
			if got := h.rows.readCount(rowB.AuthorizationID); got != 2 {
				t.Fatalf("rowB reads after LRU eviction=%d, want 2", got)
			}
		})
	})

	t.Run("bounded_by_stream_end_of_life", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{startRun: true})
			defer h.stopRun()
			h.rows.by[baseRow.AuthorizationID] = baseRow
			// baseRow end_of_life is 2026-10-14T14:00:00Z; harness starts at 12:00:10Z.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(pythonAcceptBody(1, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("initial: %+v", ev)
			}
			if h.rows.readCount(baseRow.AuthorizationID) != 1 {
				t.Fatalf("reads=%d, want 1", h.rows.readCount(baseRow.AuthorizationID))
			}

			// Move clock to 13:59:59Z (1 second before EOL): refresh policy/snapshot claims to match clock, still hits cache.
			h.advance(1*time.Hour + 59*time.Minute + 49*time.Second)
			pol, polC, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true, &routingsnapshot.EdgeHeartbeats{})
			snap, snapC, _ := buildSignedSnapshot(t, h.snapPrv, h.snapKid, h.clock().Unix()-60, []hbCatalogEndpoint{{
				ID: "openai/gpt-made-up@openai/prepaid", Provider: "openai", ModelID: "openai/gpt-made-up",
			}})
			h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: polC})
			h.edge.poller.current.Store(hold(snap, snapC))

			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.rows.readCount(baseRow.AuthorizationID) != 1 {
				t.Fatalf("before EOL: ev=%+v reads=%d", ev, h.rows.readCount(baseRow.AuthorizationID))
			}

			// Move clock to 14:00:00Z (at EOL): expired, re-reads Spanner and does NOT re-cache!
			h.advance(time.Second)
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.rows.readCount(baseRow.AuthorizationID) != 2 {
				t.Fatalf("at EOL: ev=%+v reads=%d", ev, h.rows.readCount(baseRow.AuthorizationID))
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("expired row re-entered cache: len=%d", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("forget_on_finished_and_retry_keep_on_stale_seq", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			okResp := pythonAcceptBody(1, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())

			warm := func(wantReads int) {
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					_, _ = w.Write([]byte(okResp))
				})
				h.sendSigned(acceptVec.RequestBody)
				if ev := h.waitEnd(); ev.end != "same" {
					t.Fatalf("warm: %+v", ev)
				}
				if got := h.rows.readCount(baseRow.AuthorizationID); got != wantReads {
					t.Fatalf("warm reads=%d, want %d", got, wantReads)
				}
			}

			warm(1)
			// Non-terminal owner refusal (409 stale_seq by=owner): keeps cached row.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, "stale_seq")))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_refused" {
				t.Fatalf("stale_seq: %+v", ev)
			}
			warm(1) // still 1 read!

			// Finished by owner (409 already_terminal by=owner): forgets row -> next read is #2.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_refused" || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("owner already_terminal: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			warm(2)

			// Retry (503 owner unavailable without owner header): counts retry and forgets row -> next read is #3.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "retry" || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("retry: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			warm(3)

			// Finished (404 unknown_authorization by=python): forgets row and re-reads once (#4) -> next warm is #5.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusNotFound)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusNotFound, edgeheartbeat.ReasonUnknownAuthorization)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("404 forget: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			warm(5)
		})
	})

	t.Run("concurrent_forget_invalidates_inflight_read", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c := newHeartbeatRowCache(16)
			parsed, st := edgeheartbeat.ParseRow(baseRow)
			if st != edgeheartbeat.RowOK || parsed == nil {
				t.Fatalf("ParseRow: %v", st)
			}
			now := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
			_, _, hit, flight, _, owner := c.lookupOrJoin(parsed.AuthorizationID, now, time.Second)
			if hit || !owner || flight == nil {
				t.Fatalf("expected new flight, got hit=%v owner=%v", hit, owner)
			}
			c.forget(parsed.AuthorizationID)
			c.finishFlight(parsed.AuthorizationID, flight, parsed, baseRow, now)
			flight.cancel()
			if _, _, hit := c.get(parsed.AuthorizationID, now); hit || c.len() != 0 {
				t.Fatalf("invalidated in-flight read must not enter cache: hit=%v len=%d", hit, c.len())
			}
		})
	})
}

// TestHeartbeatTraceHeaders verifies that trace headers pass through to Python
// unchanged and cloudTraceID extracts X-Cloud-Trace-Context / traceparent for
// diff and apart logs exactly as Python's cloud_trace_id does.
func TestHeartbeatTraceHeaders(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := acceptVec.Row.toSettleRow(t)

	for _, tc := range []struct {
		name    string
		headers http.Header
		want    string
	}{
		{
			name:    "cloud_trace_context_upper_lowercased",
			headers: http.Header{"X-Cloud-Trace-Context": {"0123456789ABCDEF0123456789abcdef/42;o=1"}},
			want:    "0123456789abcdef0123456789abcdef",
		},
		{
			name:    "traceparent_fallback",
			headers: http.Header{"Traceparent": {"00-fedcba9876543210fedcba9876543210-1122334455667788-01"}},
			want:    "fedcba9876543210fedcba9876543210",
		},
		{
			name:    "all_zeros_ignored",
			headers: http.Header{"X-Cloud-Trace-Context": {"00000000000000000000000000000000/1;o=1"}},
			want:    "-",
		},
		{
			name: "hop_by_hop_connection_dropped",
			headers: http.Header{
				"Connection":            {"X-Cloud-Trace-Context"},
				"X-Cloud-Trace-Context": {"0123456789abcdef0123456789abcdef/1;o=1"},
				"Traceparent":           {"00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-1122334455667788-01"},
			},
			want: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
		},
		{
			name:    "absent",
			headers: http.Header{},
			want:    "-",
		},
	} {
		if got := cloudTraceID(tc.headers); got != tc.want {
			t.Errorf("%s: cloudTraceID = %q, want %q", tc.name, got, tc.want)
		}
	}

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{})
		h.rows.by[baseRow.AuthorizationID] = baseRow
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("X-TrustedRouter-Request-Id", "req-trace-made-up")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(pythonAcceptBody(1, acceptVec.Expect.CapMicro, "999999")))
		})
		const cloudTrace = "ABCDEF0123456789abcdef0123456789/99;o=1"
		const traceparent = "00-11111111111111111111111111111111-2222222222222222-01"
		rec := h.sendSigned(acceptVec.RequestBody, map[string][]string{
			"X-Cloud-Trace-Context": {cloudTrace},
			"Traceparent":           {traceparent},
			"X-Request-Id":          {"req-trace-made-up"},
		})
		ev := h.waitEnd()
		if ev.end != "differs" || ev.diffClass != hbDiffRunningMicro {
			t.Fatalf("got %+v", ev)
		}
		saw := h.lastUpstream()
		if saw.headers.Get("X-Cloud-Trace-Context") != cloudTrace ||
			saw.headers.Get("Traceparent") != traceparent ||
			saw.headers.Get("X-Request-Id") != "req-trace-made-up" {
			t.Fatalf("trace headers altered on proxy: %v", saw.headers)
		}
		if rec.Header().Get("X-TrustedRouter-Request-Id") != "req-trace-made-up" {
			t.Fatalf("response request-id missing: %v", rec.Header())
		}
		diffs := h.diffLines()
		if len(diffs) != 1 || !strings.Contains(diffs[0], "trace=abcdef0123456789abcdef0123456789") {
			t.Fatalf("diff line missing lowercased trace id: %v", diffs)
		}
	})
}

// TestHeartbeatMinuteLineTotalsAndConfig checks minute-line parsing via
// ParseCountsLine, monotonic totals, last=1 flush via WaitHeartbeats, and
// invalid HeartbeatConfig rejection.
func TestHeartbeatMinuteLineTotalsAndConfig(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := acceptVec.Row.toSettleRow(t)

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{startRun: true})
		h.rows.by[baseRow.AuthorizationID] = baseRow

		// 1. same
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(pythonAcceptBody(1, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())))
		})
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("same: %+v", ev)
		}

		// 2. owner_refused
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set(heartbeatRefusalByHeader, "owner")
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, "stale_seq")))
		})
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "owner_refused" {
			t.Fatalf("owner_refused: %+v", ev)
		}

		// 3. differs (running_micro)
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(pythonAcceptBody(1, acceptVec.Expect.CapMicro, "151")))
		})
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "differs" || ev.diffClass != hbDiffRunningMicro {
			t.Fatalf("differs: %+v", ev)
		}

		// 4. passed.body
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"detail":"bad"}`))
		})
		h.sendSigned("{bad")
		if ev := h.waitEnd(); ev.end != "passed.body" {
			t.Fatalf("passed.body: %+v", ev)
		}

		// Trigger minute tick inside bubble.
		time.Sleep(time.Minute)
		synctest.Wait()

		// Stop worker and flush final last=1 totals.
		h.stopRun()
		h.edge.WaitHeartbeats(context.Background())
		// A second flush after last=1 is a no-op.
		h.edge.heartbeats.flush(true)

		lines := parsedLines(t, h.logs)
		if len(lines) != 2 {
			t.Fatalf("expected 2 heartbeat minute lines (tick + last), got %d: %+v", len(lines), lines)
		}
		first := lines[0]
		if first.Of != CountsHeartbeats || first.Counts["arrived"] != 4 ||
			!maps.Equal(first.ByName["ends"], map[string]int64{"differs": 1, "owner_refused": 1, "passed": 1, "same": 1}) ||
			!maps.Equal(first.ByName["diffs"], map[string]int64{"running_micro": 1}) ||
			!maps.Equal(first.ByName["reasons"], map[string]int64{"body": 1}) {
			t.Fatalf("first minute line mismatch: %+v", first)
		}
		second := lines[1]
		if second.Of != CountsHeartbeats || second.Counts["arrived"] != 0 || len(second.ByName["ends"]) != 0 {
			t.Fatalf("second minute line should be reset empty period: %+v", second)
		}

		h.logs.mu.Lock()
		var totals []string
		for _, l := range h.logs.lines {
			if strings.HasPrefix(l, heartbeatsTotalPrefix) {
				totals = append(totals, l)
			}
		}
		h.logs.mu.Unlock()
		if len(totals) != 2 || !strings.Contains(totals[0], " last=0 ") || !strings.Contains(totals[1], " last=1 ") {
			t.Fatalf("totals lines = %v, want [last=0, last=1]", totals)
		}
		if !strings.Contains(totals[1], `totals={"arrived":4,"differs":1,"owner_refused":1,"passed.body":1,"same":1}`) {
			t.Fatalf("final totals unexpected: %s", totals[1])
		}

		// The passes' totals of the same edge name the same process.
		h.edge.FlushPasses()
		passes := h.logs.with(heartbeatTotalPrefix)
		if len(passes) == 0 {
			t.Fatal("no totals of the heartbeats' passes")
		}
		for _, line := range append(passes, totals...) {
			if got := fields(t, line)["process"]; got != h.edge.process {
				t.Fatalf("process=%q, want %q: %s", got, h.edge.process, line)
			}
		}
	})

	// Config validation checks.
	up, _ := url.Parse("http://upstream.internal")
	snapURL, _ := url.Parse("http://upstream.internal/snap")
	polURL, _ := url.Parse("http://upstream.internal/pol")
	_, pub := hbBootKey(0x55)
	keys := []SnapshotKey{{Kid: "k", PublicKey: pub}}
	plane := "gcp/us-central1"
	baseCfg := func() Config {
		return Config{
			Token:    hbTestToken,
			Upstream: up,
			Boots:    &hbFakeBoots{},
			Snapshot: SnapshotConfig{URL: snapURL, Keys: keys, Plane: plane},
			Policy:   PolicyConfig{URL: polURL, Keys: keys, Plane: plane},
			Heartbeats: &HeartbeatConfig{
				Rows: &hbFakeRows{},
			},
		}
	}
	for _, tc := range []struct {
		name string
		mut  func(*Config)
	}{
		{"missing_snapshot", func(c *Config) { c.Snapshot.URL = nil }},
		{"missing_policy", func(c *Config) { c.Policy.URL = nil }},
		{"nil_rows", func(c *Config) { c.Heartbeats.Rows = nil }},
		{"neg_at_once", func(c *Config) { c.Heartbeats.AtOnce = -1 }},
		{"neg_read_within", func(c *Config) { c.Heartbeats.ReadWithin = -time.Second }},
		{"neg_cache_size", func(c *Config) { c.Heartbeats.CacheSize = -1 }},
	} {
		cfg := baseCfg()
		tc.mut(&cfg)
		if _, err := New(cfg); err == nil {
			t.Errorf("%s: expected New to reject invalid config", tc.name)
		}
	}
}

func cloneSettledVectorRowWithID(t *testing.T, base store.SettleRow, newID string) store.SettleRow {
	t.Helper()
	out := base
	oldGen := gwauth.GenerationID(base.AuthorizationID)
	newGen := gwauth.GenerationID(newID)
	out.AuthorizationID = newID
	payload := strings.Replace(base.Payload.StringVal, `"`+base.AuthorizationID+`"`, `"`+newID+`"`, 1)
	payload = strings.Replace(payload, `"`+oldGen+`"`, `"`+newGen+`"`, 1)
	out.Payload = spanner.NullString{StringVal: payload, Valid: true}
	if _, st := edgeheartbeat.ParseRow(out); st != edgeheartbeat.RowOK {
		t.Fatalf("cloneSettledVectorRowWithID produced status %v, want RowOK", st)
	}
	return out
}

// TestHeartbeatNoRulesSkipsTraceHeaderParsing holds Decision 11: when the policy
// has no fastpath_edge_heartbeats member, trace headers are not parsed.
func TestHeartbeatNoRulesSkipsTraceHeaderParsing(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	bubble.Test(t, func(t *testing.T) {
		hOff := newHeartbeatHarness(t, hbOpts{noRules: true})
		var offCalls atomic.Int32
		hOff.edge.heartbeats.traceID = func(hdr http.Header) string {
			offCalls.Add(1)
			return cloudTraceID(hdr)
		}
		hOff.rows.by[row.AuthorizationID] = row
		hOff.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(pyBody))
		})
		hOff.sendSigned(vec.RequestBody, map[string][]string{
			"X-Cloud-Trace-Context": {"0123456789abcdef0123456789abcdef/1;o=1"},
		})
		if ev := hOff.waitEnd(); ev.end != "passed.no_rules" {
			t.Fatalf("noRules end=%+v, want passed.no_rules", ev)
		}
		if got := offCalls.Load(); got != 0 {
			t.Fatalf("trace header parser called %d times on no_rules path, want 0", got)
		}

		hOn := newHeartbeatHarness(t, hbOpts{})
		var onCalls atomic.Int32
		hOn.edge.heartbeats.traceID = func(hdr http.Header) string {
			onCalls.Add(1)
			return cloudTraceID(hdr)
		}
		hOn.rows.by[row.AuthorizationID] = row
		hOn.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(pyBody))
		})
		hOn.sendSigned(vec.RequestBody, map[string][]string{
			"X-Cloud-Trace-Context": {"0123456789abcdef0123456789abcdef/1;o=1"},
		})
		if ev := hOn.waitEnd(); ev.end != "same" {
			t.Fatalf("enabled end=%+v, want same", ev)
		}
		if got := onCalls.Load(); got != 1 {
			t.Fatalf("trace header parser called %d times when enabled, want 1", got)
		}
	})
}

// TestHeartbeatStreamsBodyWithoutBuffering holds Decision 1: heartbeats stream
// to Python through the body tap without buffering ahead of forwarding, both
// with and without a boot header; a body read error is never answered with a
// local 400; and a streamed body over maxBody still reaches Python unchanged.
func TestHeartbeatStreamsBodyWithoutBuffering(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	bootMissingVec := heartbeatVectorNamed(t, "refuse_boot_absent")
	bootMissingRow := bootMissingVec.Row.toSettleRow(t)
	bootMissingBody := pythonRefusalBody(http.StatusUnauthorized, edgeheartbeat.ReasonBootNotAccepted)

	for _, withBoot := range []bool{false, true} {
		name := "without_boot"
		if withBoot {
			name = "with_boot"
		}
		t.Run("streams_"+name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				reqBody := bootMissingVec.RequestBody
				reqRow := bootMissingRow
				respCode := http.StatusUnauthorized
				respBody := bootMissingBody
				respRefusalBy := "python"
				if withBoot {
					reqBody = vec.RequestBody
					reqRow = row
					respCode = http.StatusOK
					respBody = pyBody
					respRefusalBy = ""
				}
				split := len(reqBody) / 2
				firstChunkSeen := make(chan struct{})
				var upBody []byte
				rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					buf := make([]byte, split)
					if _, err := io.ReadFull(r.Body, buf); err != nil {
						return nil, err
					}
					close(firstChunkSeen)
					rest, err := io.ReadAll(r.Body)
					_ = r.Body.Close()
					if err != nil {
						return nil, err
					}
					upBody = append(buf, rest...)
					rec := httptest.NewRecorder()
					rec.Header().Set("Content-Type", "application/json")
					if respRefusalBy != "" {
						rec.Header().Set(heartbeatRefusalByHeader, respRefusalBy)
					}
					rec.WriteHeader(respCode)
					_, _ = rec.Write([]byte(respBody))
					resp := rec.Result()
					resp.Request = r
					return resp, nil
				})
				h := newHeartbeatHarness(t, hbOpts{transport: rt})
				h.rows.by[reqRow.AuthorizationID] = reqRow

				pr, pw := io.Pipe()
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
				req.ContentLength = -1
				req.Header.Set(TokenHeader, hbTestToken)
				req.Header.Set("Content-Type", "application/json")
				if withBoot {
					req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(reqBody)))
				}
				rec := httptest.NewRecorder()
				done := make(chan struct{})
				go func() {
					defer close(done)
					h.edge.ServeHTTP(rec, req)
				}()

				// Write only the first half; upstream must receive it BEFORE the second half is sent.
				if _, err := pw.Write([]byte(reqBody[:split])); err != nil {
					t.Fatal(err)
				}
				<-firstChunkSeen
				if _, err := pw.Write([]byte(reqBody[split:])); err != nil {
					t.Fatal(err)
				}
				if err := pw.Close(); err != nil {
					t.Fatal(err)
				}
				<-done
				ev := h.waitEnd()
				if string(upBody) != reqBody {
					t.Fatalf("upstream body mismatch: got %q, want %q", upBody, reqBody)
				}
				if rec.Code != respCode || ev.end != "same" {
					t.Fatalf("code=%d ev=%+v, want %d/same", rec.Code, ev, respCode)
				}
			})
		})
	}

	t.Run("body_read_error_forwards_without_local_400", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var upstreamReached atomic.Bool
			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				upstreamReached.Store(true)
				_, err := io.ReadAll(r.Body)
				_ = r.Body.Close()
				return nil, err
			})
			h := newHeartbeatHarness(t, hbOpts{transport: rt})
			pr, pw := io.Pipe()
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(rec, req)
			}()
			_, _ = pw.Write([]byte(`{"partial":`))
			_ = pw.CloseWithError(errors.New("upload dropped"))
			<-done
			ev := h.waitEnd()
			if !upstreamReached.Load() {
				t.Fatal("request did not stream to upstream proxy transport before body read error")
			}
			if rec.Code == http.StatusBadRequest {
				t.Fatalf("must not synthesize local 400 on body read error; got %d", rec.Code)
			}
			if ev.end != "failed.body" {
				t.Fatalf("ev=%+v, want failed.body", ev)
			}
		})
	})

	t.Run("bound_admitter_no_workspace_named_streams_without_buffering", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			split := len(vec.RequestBody) / 2
			firstChunkSeen := make(chan struct{})
			var upBody []byte
			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				buf := make([]byte, split)
				if _, err := io.ReadFull(r.Body, buf); err != nil {
					return nil, err
				}
				close(firstChunkSeen)
				rest, err := io.ReadAll(r.Body)
				_ = r.Body.Close()
				if err != nil {
					return nil, err
				}
				upBody = append(buf, rest...)
				rec := httptest.NewRecorder()
				rec.Header().Set("Content-Type", "application/json")
				rec.WriteHeader(http.StatusOK)
				_, _ = rec.Write([]byte(pyBody))
				resp := rec.Result()
				resp.Request = r
				return resp, nil
			})
			adm := &hbFakeAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{transport: rt, admitter: adm})
			h.rows.by[row.AuthorizationID] = row

			pr, pw := io.Pipe()
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			rec := httptest.NewRecorder()
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(rec, req)
			}()

			// If the workspace guard is removed with a bound admitter, the edge
			// buffers r.Body before forwarding and deadlocks before firstChunkSeen.
			if _, err := pw.Write([]byte(vec.RequestBody[:split])); err != nil {
				t.Fatal(err)
			}
			<-firstChunkSeen
			if _, err := pw.Write([]byte(vec.RequestBody[split:])); err != nil {
				t.Fatal(err)
			}
			if err := pw.Close(); err != nil {
				t.Fatal(err)
			}
			<-done
			ev := h.waitEnd()
			if string(upBody) != vec.RequestBody {
				t.Fatalf("upstream body mismatch: got %q, want %q", upBody, vec.RequestBody)
			}
			if rec.Code != http.StatusOK || ev.end != "same" || adm.count() != 0 {
				t.Fatalf("code=%d ev=%+v owner=%d, want 200/same/0", rec.Code, ev, adm.count())
			}
			cached, _, ok := h.edge.heartbeats.cache.get(row.AuthorizationID, h.clock())
			if !ok || cached == nil {
				t.Fatal("expected cached open row after comparison")
			}
			if cached.Admission != "" {
				t.Fatalf("cached row computed Admission %q with no workspace named", cached.Admission)
			}
			for _, cand := range cached.PricingSnapshot.Candidates {
				if cand.Raw != nil {
					t.Fatalf("cached row retained raw pricing object for %s with no workspace named", cand.EndpointID)
				}
			}
		})
	})

	t.Run("streamed_body_over_max_reaches_python_unchanged", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var sawBytes atomic.Int64
			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				n, err := io.Copy(io.Discard, r.Body)
				_ = r.Body.Close()
				if err != nil {
					return nil, err
				}
				sawBytes.Store(n)
				rec := httptest.NewRecorder()
				rec.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = rec.Write([]byte(`too large`))
				resp := rec.Result()
				resp.Request = r
				return resp, nil
			})
			h := newHeartbeatHarness(t, hbOpts{transport: rt})
			wantLen := int64(maxBody + 64)
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, io.LimitReader(zeroReader{}, wantLen))
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			ev := h.waitEnd()
			if sawBytes.Load() != wantLen || rec.Code != http.StatusRequestEntityTooLarge || ev.end != "failed.body" {
				t.Fatalf("saw=%d code=%d ev=%+v", sawBytes.Load(), rec.Code, ev)
			}
		})
	})
}

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = 'a'
	}
	return len(p), nil
}

// TestHeartbeatCoalescesConcurrentCacheMisses holds Decision 2: concurrent
// cache misses for the same authorization share a single Spanner read.
func TestHeartbeatCoalescesConcurrentCacheMisses(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{})
		h.rows.by[row.AuthorizationID] = row
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(pyBody))
		})

		readStarted := make(chan struct{})
		releaseRead := make(chan struct{})
		var calls atomic.Int32
		h.rows.hook = func(_ context.Context, id string) (store.SettleRow, bool, error) {
			if calls.Add(1) == 1 {
				close(readStarted)
			}
			<-releaseRead
			return row, true, nil
		}

		go h.sendSigned(vec.RequestBody)
		<-readStarted
		go h.sendSigned(vec.RequestBody)
		synctest.Wait()

		if got := h.rows.readCount(row.AuthorizationID); got != 1 {
			t.Fatalf("concurrent cache misses issued %d Spanner reads, want 1", got)
		}
		close(releaseRead)
		ev1 := h.waitEnd()
		ev2 := h.waitEnd()
		if ev1.end != "same" || ev2.end != "same" {
			t.Fatalf("coalesced results: ev1=%+v ev2=%+v, want both same", ev1, ev2)
		}
		if got := h.rows.readCount(row.AuthorizationID); got != 1 || h.edge.heartbeats.cache.len() != 1 {
			t.Fatalf("final reads=%d cache=%d, want 1 and 1", got, h.edge.heartbeats.cache.len())
		}
	})
}

// TestHeartbeatEarlyPassEvictsCacheOnTerminalOrRetry holds Decision 3: whatever
// ends the edge's own verdict early still reads Python's answer and drops the
// cached row when Python reports a finished stream or a retry.
func TestHeartbeatEarlyPassEvictsCacheOnTerminalOrRetry(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	cases := []struct {
		name      string
		setup     func(t *testing.T, h *hbHarness)
		status    int
		refusalBy string
		body      string
		wantEnd   string
	}{
		{
			name: "no_snapshot_evicts_on_owner_already_terminal",
			setup: func(t *testing.T, h *hbHarness) {
				snap, snapClaims, _ := buildSignedSnapshot(t, h.snapPrv, h.snapKid, h.clock().Unix()-7200, nil)
				h.edge.poller.current.Store(hold(snap, snapClaims))
			},
			status:    http.StatusConflict,
			refusalBy: "owner",
			body:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
			wantEnd:   "passed.no_snapshot",
		},
		{
			name: "no_snapshot_evicts_on_503_retry",
			setup: func(t *testing.T, h *hbHarness) {
				snap, snapClaims, _ := buildSignedSnapshot(t, h.snapPrv, h.snapKid, h.clock().Unix()-7200, nil)
				h.edge.poller.current.Store(hold(snap, snapClaims))
			},
			status:  http.StatusServiceUnavailable,
			body:    pythonOwnerRetryBody(),
			wantEnd: "passed.no_snapshot",
		},
		{
			name: "boot_unread_evicts_on_owner_already_terminal",
			setup: func(_ *testing.T, h *hbHarness) {
				h.edge.mu.Lock()
				clear(h.edge.boots)
				h.edge.mu.Unlock()
				h.boots.err = errors.New("boot read failed")
			},
			status:    http.StatusConflict,
			refusalBy: "owner",
			body:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
			wantEnd:   "passed.boot_unread",
		},
		{
			name: "boot_unread_evicts_on_503_retry",
			setup: func(_ *testing.T, h *hbHarness) {
				h.edge.mu.Lock()
				clear(h.edge.boots)
				h.edge.mu.Unlock()
				h.boots.err = errors.New("boot read failed")
			},
			status:  http.StatusServiceUnavailable,
			body:    pythonOwnerRetryBody(),
			wantEnd: "passed.boot_unread",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newHeartbeatHarness(t, hbOpts{})
				h.rows.by[row.AuthorizationID] = row
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					_, _ = w.Write([]byte(okBody))
				})
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "same" || h.edge.heartbeats.cache.len() != 1 {
					t.Fatalf("warm cache: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
				}

				tc.setup(t, h)
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					if tc.refusalBy != "" {
						w.Header().Set(heartbeatRefusalByHeader, tc.refusalBy)
					}
					w.WriteHeader(tc.status)
					_, _ = w.Write([]byte(tc.body))
				})
				h.sendSigned(vec.RequestBody)
				ev := h.waitEnd()
				if ev.end != tc.wantEnd {
					t.Fatalf("got %+v, want %s", ev, tc.wantEnd)
				}
				if h.edge.heartbeats.cache.len() != 0 {
					t.Fatalf("early pass %s left row cached (len=%d)", tc.wantEnd, h.edge.heartbeats.cache.len())
				}
			})
		})
	}
}

// TestHeartbeatUnifiedRowChangeReconciliation holds Decisions 4 and 5:
//   - a genuine boot mismatch (401 vs 409 already_terminal) is never concealed
//     by settlement, even when the row was cached open and settled since;
//   - a cache miss that reads an open row while Python reads the settled row
//     reconciles to row_changed (not differs);
//   - an invalidated in-flight read reconciles via the same unified rule;
//   - a deleted row reconciles to row_changed;
//   - an unchanged row remains differs.
func TestHeartbeatUnifiedRowChangeReconciliation(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	openRow := acceptVec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), openRow.AuthorizationID)
	okBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())

	t.Run("boot_401_vs_settled_409_remains_differs", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = openRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			// Warm cache with the open row.
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("warm: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}

			// Row settles in Spanner. Now send a request whose boot Go rejects
			// (401), while Python wrongly verifies it and answers 409 already_terminal.
			h.rows.by[openRow.AuthorizationID] = settledRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			// Send without boot header -> Go refuses 401 boot_not_accepted before checking settled.
			h.send(heartbeatPath, acceptVec.RequestBody, nil)
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRefusalStatus {
				t.Fatalf("401 vs 409 on settled row must be differs/refusal_status, got %+v", ev)
			}
			if len(h.diffLines()) != 1 {
				t.Fatalf("expected 1 diff line, got %v", h.diffLines())
			}
		})
	})

	t.Run("cache_miss_open_then_settled_reconciles_row_changed", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			var reads atomic.Int32
			h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					return openRow, true, nil
				}
				return settledRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "row_changed" {
				t.Fatalf("cache miss settlement race: got %+v, want row_changed", ev)
			}
			if reads.Load() != 2 || len(h.diffLines()) != 0 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("reads=%d diffs=%v cache=%d", reads.Load(), h.diffLines(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("invalidated_inflight_read_reconciles_row_changed", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			firstReadEntered := make(chan struct{})
			releaseFirstRead := make(chan struct{})
			var reads atomic.Int32
			h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					close(firstReadEntered)
					<-releaseFirstRead
					return openRow, true, nil
				}
				return settledRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.sendSigned(acceptVec.RequestBody)
			}()
			<-firstReadEntered
			// Another heartbeat sees a terminal answer and invalidates the flight in progress.
			h.edge.heartbeats.cache.forget(openRow.AuthorizationID)
			close(releaseFirstRead)
			<-done
			ev := h.waitEnd()
			if ev.end != "row_changed" {
				t.Fatalf("invalidated in-flight read: got %+v, want row_changed", ev)
			}
			if reads.Load() != 2 || len(h.diffLines()) != 0 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("reads=%d diffs=%v cache=%d", reads.Load(), h.diffLines(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("deleted_row_between_reads_reconciles_row_changed", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = openRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("warm: %+v", ev)
			}
			delete(h.rows.by, openRow.AuthorizationID)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusNotFound)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusNotFound, edgeheartbeat.ReasonUnknownAuthorization)))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "row_changed" || len(h.diffLines()) != 0 {
				t.Fatalf("deleted row: ev=%+v diffs=%v", ev, h.diffLines())
			}
		})
	})
}

// TestHeartbeatCacheClockAtArrivalAndUse holds Decision 6: the clock is read
// when the row arrives (so a read crossing EOL never inserts) and when the
// cache is consulted (so a body stream or boot check crossing EOL never uses
// an expired entry).
func TestHeartbeatCacheClockAtArrivalAndUse(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	refreshMeta := func(t *testing.T, h *hbHarness) {
		pol, polC, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true, &routingsnapshot.EdgeHeartbeats{})
		snap, snapC, _ := buildSignedSnapshot(t, h.snapPrv, h.snapKid, h.clock().Unix()-60, []hbCatalogEndpoint{{
			ID: "openai/gpt-made-up@openai/prepaid", Provider: "openai", ModelID: "openai/gpt-made-up",
		}})
		h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: polC})
		h.edge.poller.current.Store(hold(snap, snapC))
	}

	t.Run("read_crossing_eol_never_inserts", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[row.AuthorizationID] = row
			// Move to 13:59:59Z (1 s before EOL 14:00:00Z).
			h.advance(1*time.Hour + 59*time.Minute + 49*time.Second)
			refreshMeta(t, h)

			h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
				// Read crosses EOL before returning!
				h.advance(2 * time.Second)
				return row, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "same" {
				t.Fatalf("ev=%+v, want same", ev)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("row whose read crossed EOL must not be cached, len=%d", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("boot_check_crossing_eol_never_uses_expired_cache", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			// Warm cache at 12:00:10Z.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.rows.readCount(row.AuthorizationID) != 1 {
				t.Fatalf("warm: ev=%+v reads=%d", ev, h.rows.readCount(row.AuthorizationID))
			}

			// Advance to 13:59:59Z (1 s before EOL). Boot lookup crosses EOL.
			h.advance(1*time.Hour + 59*time.Minute + 49*time.Second)
			refreshMeta(t, h)
			// Clear edge's in-memory boot cache so e.boot invokes h.boots.hook.
			h.edge.mu.Lock()
			clear(h.edge.boots)
			h.edge.mu.Unlock()
			boot := h.boots.by[h.bootKid]
			h.boots.hook = func(_ context.Context, _ string) (Boot, bool, error) {
				h.advance(2 * time.Second)
				return boot, true, nil
			}

			h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "same" {
				t.Fatalf("ev=%+v, want same", ev)
			}
			if got := h.rows.readCount(row.AuthorizationID); got != 2 {
				t.Fatalf("expired cached row was consumed after boot check crossed EOL (reads=%d, want 2)", got)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("expired row remained in cache, len=%d", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("body_stream_crossing_eol_never_uses_expired_cache", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			split := len(vec.RequestBody) / 2
			firstChunkSeen := make(chan struct{})
			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				if r.ContentLength < 0 {
					buf := make([]byte, split)
					if _, err := io.ReadFull(r.Body, buf); err != nil {
						return nil, err
					}
					close(firstChunkSeen)
				}
				_, err := io.ReadAll(r.Body)
				_ = r.Body.Close()
				if err != nil {
					return nil, err
				}
				rec := httptest.NewRecorder()
				rec.Header().Set("Content-Type", "application/json")
				_, _ = rec.Write([]byte(okBody))
				resp := rec.Result()
				resp.Request = r
				return resp, nil
			})
			h := newHeartbeatHarness(t, hbOpts{transport: rt})
			h.rows.by[row.AuthorizationID] = row
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.rows.readCount(row.AuthorizationID) != 1 {
				t.Fatalf("warm: ev=%+v reads=%d", ev, h.rows.readCount(row.AuthorizationID))
			}

			// Move to 13:59:59Z (1 s before EOL), start streaming body, advance past EOL mid-upload.
			h.advance(1*time.Hour + 59*time.Minute + 49*time.Second)
			refreshMeta(t, h)
			pr, pw := io.Pipe()
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(httptest.NewRecorder(), req)
			}()
			if _, err := pw.Write([]byte(vec.RequestBody[:split])); err != nil {
				t.Fatal(err)
			}
			<-firstChunkSeen
			h.advance(2 * time.Second)
			if _, err := pw.Write([]byte(vec.RequestBody[split:])); err != nil {
				t.Fatal(err)
			}
			if err := pw.Close(); err != nil {
				t.Fatal(err)
			}
			<-done
			ev := h.waitEnd()
			if ev.end != "same" {
				t.Fatalf("ev=%+v, want same", ev)
			}
			if got := h.rows.readCount(row.AuthorizationID); got != 2 {
				t.Fatalf("expired cached row was consumed after body stream crossed EOL (reads=%d, want 2)", got)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("expired row remained in cache, len=%d", h.edge.heartbeats.cache.len())
			}
		})
	})
}

// TestHeartbeatMediaTypeMatchesFastAPI holds Decision 7: only requests whose
// Content-Type FastAPI 0.163.1 parses as JSON enter comparison; all others
// pass through unbuffered as passed.content_type.
func TestHeartbeatMediaTypeMatchesFastAPI(t *testing.T) {
	for _, tc := range []struct {
		name    string
		headers http.Header
		want    bool
	}{
		{"absent", http.Header{}, false},
		{"empty", http.Header{"Content-Type": {""}}, false},
		{"spaces_only", http.Header{"Content-Type": {"   "}}, false},
		{"text_plain", http.Header{"Content-Type": {"text/plain"}}, false},
		{"application_json", http.Header{"Content-Type": {"application/json"}}, true},
		{"upper_with_charset", http.Header{"Content-Type": {"APPLICATION/JSON; charset=utf-8"}}, true},
		{"space_before_semi", http.Header{"Content-Type": {"application/json ; charset=latin-1"}}, true},
		{"problem_json", http.Header{"Content-Type": {"application/problem+json"}}, true},
		{"vendor_plus_json", http.Header{"Content-Type": {"application/vnd.tr+json; version=1"}}, true},
		{"bare_plus_json", http.Header{"Content-Type": {"application/+json"}}, true},
		{"python_latin1_ws", http.Header{"Content-Type": {"\tapplication/json\xa0;x=1"}}, true},
		{"extra_slash", http.Header{"Content-Type": {"application/json/extra"}}, false},
		{"json2", http.Header{"Content-Type": {"application/json2"}}, false},
		{"space_after_slash", http.Header{"Content-Type": {"application/ json"}}, false},
		{"leading_semicolon", http.Header{"Content-Type": {";application/json"}}, false},
		{"hop_by_hop_stripped", http.Header{
			"Connection":   {"Content-Type"},
			"Content-Type": {"application/json"},
		}, false},
		{"first_header_wins_json", http.Header{
			"Content-Type": {"application/json", "text/plain"},
		}, true},
		{"first_header_wins_text", http.Header{
			"Content-Type": {"text/plain", "application/json"},
		}, false},
	} {
		if got := fastapiParsesJSON(tc.headers); got != tc.want {
			t.Errorf("%s: fastapiParsesJSON = %v, want %v", tc.name, got, tc.want)
		}
	}

	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{})
		h.rows.by[row.AuthorizationID] = row

		// text/plain with valid signed JSON body: FastAPI returns 422, edge passes passed.content_type (0 diffs, 0 row reads).
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"detail":"validation error"}`))
		})
		for _, ct := range []string{"text/plain", ""} {
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
			req.Header.Set(TokenHeader, hbTestToken)
			if ct != "" {
				req.Header.Set("Content-Type", ct)
			}
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			ev := h.waitEnd()
			if rec.Code != http.StatusUnprocessableEntity || ev.end != "passed.content_type" {
				t.Fatalf("ct=%q: code=%d ev=%+v, want 422/passed.content_type", ct, rec.Code, ev)
			}
		}
		if h.rows.totalReads() != 0 || len(h.diffLines()) != 0 {
			t.Fatalf("non-json content-type read rows (%d) or logged diffs (%v)", h.rows.totalReads(), h.diffLines())
		}

		// application/problem+json; charset=utf-8 IS parsed as JSON by FastAPI -> compared normally.
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(okBody))
		})
		req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
		req.Header.Set(TokenHeader, hbTestToken)
		req.Header.Set("Content-Type", "application/problem+json; charset=utf-8")
		req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, req)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("application/problem+json: got %+v, want same", ev)
		}
	})
}

// TestHeartbeat503RetryAttributionAndEviction holds Decision 8: Python's 503
// retry answer is counted as retry (not owner_retry) unless Python's header
// says owner, and drops the cached row in every case.
func TestHeartbeat503RetryAttributionAndEviction(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	for _, tc := range []struct {
		name      string
		refusalBy string
		wantEnd   string
	}{
		{"no_header_is_retry", "", "retry"},
		{"python_header_is_retry", "python", "retry"},
		{"owner_header_is_owner_retry", "owner", "owner_retry"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newHeartbeatHarness(t, hbOpts{})
				h.rows.by[row.AuthorizationID] = row
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					_, _ = w.Write([]byte(okBody))
				})
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "same" || h.edge.heartbeats.cache.len() != 1 {
					t.Fatalf("warm: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
				}

				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("Retry-After", "1")
					if tc.refusalBy != "" {
						w.Header().Set(heartbeatRefusalByHeader, tc.refusalBy)
					}
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(pythonOwnerRetryBody()))
				})
				h.sendSigned(vec.RequestBody)
				ev := h.waitEnd()
				if ev.end != tc.wantEnd {
					t.Fatalf("got %+v, want %s", ev, tc.wantEnd)
				}
				if h.edge.heartbeats.cache.len() != 0 {
					t.Fatalf("503 retry must evict cache, len=%d", h.edge.heartbeats.cache.len())
				}
			})
		})
	}
}

// TestHeartbeatNoPerHeartbeatLinesAndBoundedShutdown holds Decision 9:
//   - no per-heartbeat log line for owner_refused, retry, owner_retry,
//     row_changed, unanswered, gap, or failed (counts go on the minute/totals lines);
//   - only differences write an error line, through a bounded queue;
//   - shutdown wait for the line queue is bounded by ctx so last=1 is always written.
func TestHeartbeatNoPerHeartbeatLinesAndBoundedShutdown(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), row.AuthorizationID)

	t.Run("no_apart_lines_for_non_diff_outcomes", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{atOnce: 1})
			h.rows.by[row.AuthorizationID] = row

			// owner_refused
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, "stale_seq")))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_refused" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()

			// retry
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "retry" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()

			// unanswered
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.WriteHeader(http.StatusInternalServerError)
				_, _ = w.Write([]byte(`err`))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "unanswered" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()

			// gap.body
			laxBody := strings.Replace(vec.RequestBody, `"seq":1`, `"seq":"1"`, 1)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(pythonAcceptBody(1, 200, "150")))
			})
			h.sendSigned(laxBody)
			if ev := h.waitEnd(); ev.end != "gap.body" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()

			// failed.busy
			sl := h.edge.heartbeats.acquireSlot()
			if sl == nil {
				t.Fatal("expected free slot after comparison goroutine ended")
			}
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "failed.busy" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()
			sl.release()

			// row_changed
			var reads atomic.Int32
			h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					return row, true, nil
				}
				return settledRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "row_changed" {
				t.Fatalf("got %+v", ev)
			}
			h.waitInflight()

			// Before flush, zero log lines should have been emitted!
			h.logs.mu.Lock()
			beforeFlush := len(h.logs.lines)
			h.logs.mu.Unlock()
			if beforeFlush != 0 {
				t.Fatalf("expected 0 per-heartbeat log lines before flush, got %d: %v", beforeFlush, h.logs.lines)
			}
			if len(h.diffLines()) != 0 {
				t.Fatalf("expected 0 diff lines, got %v", h.diffLines())
			}

			h.edge.WaitHeartbeats(context.Background())
			h.logs.mu.Lock()
			gotLines := append([]string(nil), h.logs.lines...)
			h.logs.mu.Unlock()
			if len(gotLines) != 2 {
				t.Fatalf("expected exactly 2 lines (minute + last=1 totals), got %d: %v", len(gotLines), gotLines)
			}
		})
	})

	t.Run("bounded_queue_caps_diff_lines_without_blocking_and_writes_last_1_after", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			journalEntered := make(chan struct{})
			unblockJournal := make(chan struct{})
			var written atomic.Int32
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(_ string) {
					if written.Add(1) == 1 {
						close(journalEntered)
						<-unblockJournal
					}
				},
			})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(pythonAcceptBody(1, vec.Expect.CapMicro, "999999")))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("got %+v, want differs", ev)
			}
			<-journalEntered

			// Enqueue past maxHeartbeatLineQueued without blocking.
			for i := 0; i < maxHeartbeatLineQueued+50; i++ {
				h.edge.heartbeats.writeDiffLine("fastpath.heartbeat_differs overflow")
			}

			// Release the paused writer so queued lines drain up to the cap,
			// then WaitHeartbeats writes last=1 after every queued diff line.
			close(unblockJournal)
			h.edge.WaitHeartbeats(context.Background())

			if got := int(written.Load()); got != maxHeartbeatLineQueued+1 {
				t.Fatalf("written diff lines = %d, want %d (1 in flight + %d queued cap)",
					got, maxHeartbeatLineQueued+1, maxHeartbeatLineQueued)
			}
			h.logs.mu.Lock()
			hasLast1 := false
			for _, l := range h.logs.lines {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
					hasLast1 = true
				}
			}
			h.logs.mu.Unlock()
			if !hasLast1 {
				t.Fatalf("WaitHeartbeats did not write last=1 totals: %v", h.logs.lines)
			}
		})
	})
}

// TestHeartbeatDisconnectCancelsRowRead holds Decision 10: a row read takes its
// context from the request so a caller disconnect cancels the read immediately
// and counts it as passed.row_canceled without holding a slot until ReadWithin;
// when two coalesced waiters share one flight, disconnecting one leaves the
// shared read running for the other.
func TestHeartbeatDisconnectCancelsRowRead(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	t.Run("single_caller_disconnect_stops_spanner_read", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			readEntered := make(chan struct{})
			readErrCh := make(chan error, 1)
			upstreamEntered := make(chan struct{})

			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				_, _ = io.ReadAll(r.Body)
				_ = r.Body.Close()
				close(upstreamEntered)
				<-r.Context().Done()
				return nil, r.Context().Err()
			})
			h := newHeartbeatHarness(t, hbOpts{
				readWithin: 10 * time.Second,
				atOnce:     1,
				transport:  rt,
			})
			h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
				close(readEntered)
				<-ctx.Done()
				readErrCh <- ctx.Err()
				return store.SettleRow{}, false, ctx.Err()
			}

			reqCtx, disconnect := context.WithCancel(context.Background())
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody)).WithContext(reqCtx)
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			rec := httptest.NewRecorder()
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(rec, req)
			}()

			<-readEntered
			<-upstreamEntered
			// Disconnect caller immediately (well before 10 s ReadWithin).
			disconnect()
			<-done
			if err := <-readErrCh; !errors.Is(err, context.Canceled) {
				t.Fatalf("row read err = %v, want context.Canceled", err)
			}
			ev := h.waitEnd()
			if ev.end != "passed.row_canceled" {
				t.Fatalf("got %+v, want passed.row_canceled", ev)
			}
			// Wait for the comparison goroutine to finish its deferred slot release.
			h.waitInflight()
			sl := h.edge.heartbeats.acquireSlot()
			if sl == nil {
				t.Fatal("comparison slot was not released after caller disconnect")
			}
			sl.release()
		})
	})

	t.Run("one_of_two_coalesced_waiters_disconnects", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			readEntered := make(chan struct{})
			releaseRead := make(chan struct{})
			var readCanceled atomic.Bool

			rt := hbRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				_, _ = io.ReadAll(r.Body)
				_ = r.Body.Close()
				select {
				case <-r.Context().Done():
					return nil, r.Context().Err()
				case <-releaseRead:
					rec := httptest.NewRecorder()
					rec.Header().Set("Content-Type", "application/json")
					_, _ = rec.Write([]byte(okBody))
					resp := rec.Result()
					resp.Request = r
					return resp, nil
				}
			})
			h := newHeartbeatHarness(t, hbOpts{readWithin: 10 * time.Second, transport: rt})
			h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
				close(readEntered)
				select {
				case <-ctx.Done():
					readCanceled.Store(true)
					return store.SettleRow{}, false, ctx.Err()
				case <-releaseRead:
					return row, true, nil
				}
			}

			ctx1, cancel1 := context.WithCancel(context.Background())
			req1 := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody)).WithContext(ctx1)
			req1.Header.Set(TokenHeader, hbTestToken)
			req1.Header.Set("Content-Type", "application/json")
			req1.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			done1 := make(chan struct{})
			go func() {
				defer close(done1)
				h.edge.ServeHTTP(httptest.NewRecorder(), req1)
			}()
			<-readEntered

			req2 := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(vec.RequestBody))
			req2.Header.Set(TokenHeader, hbTestToken)
			req2.Header.Set("Content-Type", "application/json")
			req2.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			done2 := make(chan struct{})
			go func() {
				defer close(done2)
				h.edge.ServeHTTP(httptest.NewRecorder(), req2)
			}()
			synctest.Wait()

			// Caller 1 disconnects while Caller 2 is still waiting on the shared flight.
			cancel1()
			<-done1
			ev1 := h.waitEnd()
			if ev1.end != "passed.row_canceled" {
				t.Fatalf("caller 1 ev=%+v, want passed.row_canceled", ev1)
			}
			if readCanceled.Load() {
				t.Fatal("shared Spanner read was canceled while caller 2 was still waiting")
			}

			close(releaseRead)
			<-done2
			ev2 := h.waitEnd()
			if ev2.end != "same" || h.rows.readCount(row.AuthorizationID) != 1 {
				t.Fatalf("caller 2 ev=%+v reads=%d, want same and 1 read", ev2, h.rows.readCount(row.AuthorizationID))
			}
		})
	})
}

// TestHeartbeatStreamVectorsThroughEdge replays every whole-stream vector from
// fastpath/testdata/edge_heartbeats_v1.json through Edge.ServeHTTP, asserting
// one Spanner read per stream, exact match on every pre-owner step, owner_refused
// on owner-refused steps, and zero differences.
func TestHeartbeatStreamVectorsThroughEdge(t *testing.T) {
	f, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	if len(f.StreamCases) < 5 {
		t.Fatalf("expected at least 5 stream cases, got %d", len(f.StreamCases))
	}
	for _, sc := range f.StreamCases {
		t.Run(sc.Name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				h := newHeartbeatHarness(t, hbOpts{endpoints: sc.CatalogEndpoints})
				row := sc.Row.toSettleRow(t)
				h.rows.by[row.AuthorizationID] = row

				for _, step := range sc.Steps {
					var wantStatus int
					var wantBody string
					var wantBy string
					if step.Expect.Accepted {
						wantStatus = http.StatusOK
						wantBody = pythonAcceptBody(step.Expect.Seq, step.Expect.CapMicro, step.Expect.RunningMicro.String())
					} else {
						wantStatus = step.Expect.Status
						wantBody = pythonRefusalBody(step.Expect.Status, step.Expect.Reason)
						wantBy = step.Expect.RefusalBy
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
						w.Header().Set("Content-Type", "application/json")
						if wantBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, wantBy)
						}
						w.WriteHeader(wantStatus)
						_, _ = w.Write([]byte(wantBody))
					})
					rec := h.sendSigned(step.RequestBody)
					ev := h.waitEnd()
					if rec.Code != wantStatus || rec.Body.String() != wantBody {
						t.Fatalf("%s: passthrough mismatch got %d %s, want %d %s",
							step.Name, rec.Code, rec.Body.String(), wantStatus, wantBody)
					}
					wantEnd := "same"
					if wantBy == "owner" {
						wantEnd = "owner_refused"
					}
					if ev.end != wantEnd || ev.diffClass != "" {
						t.Fatalf("%s: end=%q diff=%q (diffs=%v), want %q",
							step.Name, ev.end, ev.diffClass, h.diffLines(), wantEnd)
					}
				}
				if got := h.rows.readCount(row.AuthorizationID); got != 1 {
					t.Fatalf("stream read Spanner %d times, want 1", got)
				}
				if len(h.diffLines()) != 0 {
					t.Fatalf("unexpected diff lines: %v", h.diffLines())
				}
			})
		})
	}
}

// TestHeartbeatFailedRereadKeepsDifference holds Part 2 Decision 1: a failed or
// canceled reconciliation re-read explains nothing, so an observed difference
// stays a difference and its error line says reread=failed.
func TestHeartbeatFailedRereadKeepsDifference(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	openRow := acceptVec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), openRow.AuthorizationID)
	okBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())
	wrongBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, "151")

	t.Run("reread_timeout_keeps_pricing_diff", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{readWithin: 200 * time.Millisecond})
			var reads atomic.Int32
			h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					return openRow, true, nil
				}
				<-ctx.Done()
				return store.SettleRow{}, false, ctx.Err()
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(wrongBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRunningMicro {
				t.Fatalf("reread timeout: got %+v, want differs/%s", ev, hbDiffRunningMicro)
			}
			diffs := h.diffLines()
			if len(diffs) != 1 || !strings.Contains(diffs[0], "what=running_micro") || !strings.Contains(diffs[0], " reread=failed") {
				t.Fatalf("diff lines = %v, want what=running_micro and reread=failed", diffs)
			}
		})
	})

	t.Run("reread_canceled_keeps_pricing_diff", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			rereadEntered := make(chan struct{})
			h := newHeartbeatHarness(t, hbOpts{readWithin: 10 * time.Second})
			var reads atomic.Int32
			h.rows.hook = func(ctx context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					return openRow, true, nil
				}
				close(rereadEntered)
				<-ctx.Done()
				return store.SettleRow{}, false, ctx.Err()
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(wrongBody))
			})

			reqCtx, cancelReq := context.WithCancel(context.Background())
			defer cancelReq()
			origModify := h.edge.proxy.ModifyResponse
			h.edge.proxy.ModifyResponse = func(resp *http.Response) error {
				if err := origModify(resp); err != nil {
					return err
				}
				resp.Body = &afterCloseBody{
					ReadCloser: resp.Body,
					afterClose: func() {
						<-rereadEntered
						cancelReq()
					},
				}
				return nil
			}

			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(acceptVec.RequestBody)).WithContext(reqCtx)
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(acceptVec.RequestBody)))
			h.edge.ServeHTTP(httptest.NewRecorder(), req)

			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRunningMicro {
				t.Fatalf("reread canceled: got %+v, want differs/%s", ev, hbDiffRunningMicro)
			}
			diffs := h.diffLines()
			if len(diffs) != 1 || !strings.Contains(diffs[0], "what=running_micro") || !strings.Contains(diffs[0], " reread=failed") {
				t.Fatalf("diff lines = %v, want what=running_micro and reread=failed", diffs)
			}
		})
	})

	t.Run("reverse_race_at_timestamp_reread_error_keeps_diff", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = settledRow
			h.rows.hookAt = func(_ context.Context, _ string, _ time.Time) (store.SettleRow, bool, error) {
				return store.SettleRow{}, false, errors.New("spanner version gc")
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRefuseVsAccept {
				t.Fatalf("failed at-arrival reread: got %+v, want differs/%s", ev, hbDiffRefuseVsAccept)
			}
			diffs := h.diffLines()
			if len(diffs) != 1 || !strings.Contains(diffs[0], "what=refuse_vs_accept") || !strings.Contains(diffs[0], " reread=failed") {
				t.Fatalf("diff lines = %v, want what=refuse_vs_accept and reread=failed", diffs)
			}
		})
	})
}

// TestHeartbeatRereadPanicKeepsDifferenceAndCountsPanic holds Part 2 Decision 4:
// a panic in the second row read or in ReadSettleRowAt is recovered where that
// read is made, keeps the observed difference with reread=failed on its error
// line, and counts the panic under reasons.panic while keeping arrived/ends/totals
// consistent.
func TestHeartbeatRereadPanicKeepsDifferenceAndCountsPanic(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	openRow := acceptVec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), openRow.AuthorizationID)
	okBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())
	wrongBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, "151")

	t.Run("second_read_panic_keeps_diff_and_counts_panic", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			var reads atomic.Int32
			h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
				if reads.Add(1) == 1 {
					return openRow, true, nil
				}
				panic("boom in reconciliation reread")
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(wrongBody))
			})

			rec := h.sendSigned(acceptVec.RequestBody)
			if rec.Code != http.StatusOK || rec.Body.String() != wrongBody {
				t.Fatalf("reread panic disturbed python answer: %d %q", rec.Code, rec.Body.String())
			}
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRunningMicro {
				t.Fatalf("second read panic: got %+v, want differs/%s", ev, hbDiffRunningMicro)
			}
			h.edge.WaitHeartbeats(context.Background())

			diffs := h.diffLines()
			if len(diffs) != 1 || !strings.Contains(diffs[0], "what=running_micro") || !strings.Contains(diffs[0], " reread=failed") {
				t.Fatalf("diff lines = %v, want what=running_micro and reread=failed", diffs)
			}
			lines := parsedLines(t, h.logs)
			if len(lines) != 1 {
				t.Fatalf("expected 1 heartbeat minute line, got %d: %+v", len(lines), lines)
			}
			m := lines[0]
			if m.Counts["arrived"] != 1 ||
				!maps.Equal(m.ByName["ends"], map[string]int64{"differs": 1}) ||
				!maps.Equal(m.ByName["diffs"], map[string]int64{hbDiffRunningMicro: 1}) ||
				!maps.Equal(m.ByName["reasons"], map[string]int64{"panic": 1}) {
				t.Fatalf("minute line mismatch after second read panic: %+v", m)
			}
			h.logs.mu.Lock()
			gotLogs := append([]string(nil), h.logs.lines...)
			h.logs.mu.Unlock()
			foundTotal := false
			for _, l := range gotLogs {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) &&
					strings.Contains(l, " last=1 ") &&
					strings.Contains(l, `totals={"arrived":1,"differs":1}`) {
					foundTotal = true
				}
			}
			if !foundTotal {
				t.Fatalf("missing last=1 totals with arrived=1 differs=1 in %v", gotLogs)
			}
		})
	})

	t.Run("read_at_arrival_panic_keeps_diff_and_counts_panic", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = settledRow
			h.rows.hookAt = func(_ context.Context, _ string, _ time.Time) (store.SettleRow, bool, error) {
				panic("boom in ReadSettleRowAt")
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})

			rec := h.sendSigned(acceptVec.RequestBody)
			if rec.Code != http.StatusOK || rec.Body.String() != okBody {
				t.Fatalf("ReadSettleRowAt panic disturbed python answer: %d %q", rec.Code, rec.Body.String())
			}
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRefuseVsAccept {
				t.Fatalf("ReadSettleRowAt panic: got %+v, want differs/%s", ev, hbDiffRefuseVsAccept)
			}
			h.edge.WaitHeartbeats(context.Background())

			diffs := h.diffLines()
			if len(diffs) != 1 || !strings.Contains(diffs[0], "what=refuse_vs_accept") || !strings.Contains(diffs[0], " reread=failed") {
				t.Fatalf("diff lines = %v, want what=refuse_vs_accept and reread=failed", diffs)
			}
			lines := parsedLines(t, h.logs)
			if len(lines) != 1 {
				t.Fatalf("expected 1 heartbeat minute line, got %d: %+v", len(lines), lines)
			}
			m := lines[0]
			if m.Counts["arrived"] != 1 ||
				!maps.Equal(m.ByName["ends"], map[string]int64{"differs": 1}) ||
				!maps.Equal(m.ByName["diffs"], map[string]int64{hbDiffRefuseVsAccept: 1}) ||
				!maps.Equal(m.ByName["reasons"], map[string]int64{"panic": 1}) {
				t.Fatalf("minute line mismatch after ReadSettleRowAt panic: %+v", m)
			}
			h.logs.mu.Lock()
			gotLogs := append([]string(nil), h.logs.lines...)
			h.logs.mu.Unlock()
			foundTotal := false
			for _, l := range gotLogs {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) &&
					strings.Contains(l, " last=1 ") &&
					strings.Contains(l, `totals={"arrived":1,"differs":1}`) {
					foundTotal = true
				}
			}
			if !foundTotal {
				t.Fatalf("missing last=1 totals with arrived=1 differs=1 in %v", gotLogs)
			}
		})
	})
}

type afterCloseBody struct {
	io.ReadCloser
	afterClose func()
}

func (b *afterCloseBody) Close() error {
	err := b.ReadCloser.Close()
	if b.afterClose != nil {
		b.afterClose()
	}
	return err
}

// TestHeartbeatFlightRecoversRowReaderPanic holds Part 2 Decision 2: a panic in
// the row reader is recovered inside runFlight, counted as failed.panic, the
// flight is retired, and every waiter is released cleanly.
func TestHeartbeatFlightRecoversRowReaderPanic(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	t.Run("single_caller_row_reader_panic", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[row.AuthorizationID] = row
			h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
				panic("boom in row read")
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			rec := h.sendSigned(vec.RequestBody)
			if rec.Code != http.StatusOK || rec.Body.String() != okBody {
				t.Fatalf("panic disturbed python answer: %d %q", rec.Code, rec.Body.String())
			}
			ev := h.waitEnd()
			if ev.end != "failed.panic" || ev.authID != row.AuthorizationID {
				t.Fatalf("got %+v, want failed.panic for %s", ev, row.AuthorizationID)
			}
			h.waitInflight()

			// Flight must be retired: next request reads Spanner fresh and succeeds.
			h.rows.mu.Lock()
			h.rows.hook = nil
			h.rows.mu.Unlock()
			h.sendSigned(vec.RequestBody)
			if ev2 := h.waitEnd(); ev2.end != "same" {
				t.Fatalf("after panic retry: got %+v, want same", ev2)
			}
			if len(h.diffLines()) != 0 {
				t.Fatalf("unexpected diff lines: %v", h.diffLines())
			}
		})
	})

	t.Run("coalesced_waiters_released_and_flight_retired", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			readEntered := make(chan struct{})
			triggerPanic := make(chan struct{})
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[row.AuthorizationID] = row
			h.rows.hook = func(context.Context, string) (store.SettleRow, bool, error) {
				close(readEntered)
				<-triggerPanic
				panic("boom in coalesced flight")
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})

			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				h.sendSigned(vec.RequestBody)
			}()
			<-readEntered
			go func() {
				defer wg.Done()
				h.sendSigned(vec.RequestBody)
			}()
			synctest.Wait()

			close(triggerPanic)
			wg.Wait()
			ev1 := h.waitEnd()
			ev2 := h.waitEnd()
			if ev1.end != "failed.panic" || ev2.end != "failed.panic" {
				t.Fatalf("coalesced panic ends = (%+v, %+v), want both failed.panic", ev1, ev2)
			}
			h.waitInflight()
			if got := h.rows.readCount(row.AuthorizationID); got != 1 {
				t.Fatalf("coalesced reads = %d, want 1", got)
			}

			// Verify flight table is empty so a subsequent request starts a fresh read.
			h.rows.mu.Lock()
			h.rows.hook = nil
			h.rows.mu.Unlock()
			h.sendSigned(vec.RequestBody)
			if ev3 := h.waitEnd(); ev3.end != "same" {
				t.Fatalf("post-panic fresh read: got %+v, want same", ev3)
			}
			if got := h.rows.readCount(row.AuthorizationID); got != 2 {
				t.Fatalf("reads after recovery = %d, want 2", got)
			}
		})
	})
}

// TestHeartbeatReverseSettlementRaceReadsAtArrival holds Part 2 Decision 3:
// when Go refuses as already_terminal and Python accepted, Go reads the row
// once at arrival timestamp; if the row was open at arrival and re-evaluation
// agrees with Python it counts row_changed, otherwise it remains differs.
func TestHeartbeatReverseSettlementRaceReadsAtArrival(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	openRow := acceptVec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), openRow.AuthorizationID)
	okBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())
	wrongBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, "151")

	t.Run("open_at_arrival_settled_before_first_read_reconciles_row_changed", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			arrived := h.clock()
			h.rows.by[openRow.AuthorizationID] = settledRow
			// Advance clock during boot lookup to simulate a slow boot read while
			// the terminal commits before Go's authorization read.
			origBoot := h.boots.by[h.bootKid]
			h.boots.hook = func(_ context.Context, _ string) (Boot, bool, error) {
				h.advance(50 * time.Millisecond)
				return origBoot, true, nil
			}
			var gotAt time.Time
			h.rows.hookAt = func(_ context.Context, id string, at time.Time) (store.SettleRow, bool, error) {
				gotAt = at
				if id != openRow.AuthorizationID {
					t.Errorf("ReadSettleRowAt id = %q, want %q", id, openRow.AuthorizationID)
				}
				return openRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})

			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "row_changed" {
				t.Fatalf("reverse settlement race: got %+v, want row_changed", ev)
			}
			if !gotAt.Equal(arrived) {
				t.Fatalf("ReadSettleRowAt timestamp = %v, want arrival time %v", gotAt, arrived)
			}
			if h.rows.readCount(openRow.AuthorizationID) != 1 || h.rows.readAtCount(openRow.AuthorizationID) != 1 {
				t.Fatalf("strong=%d at=%d, want 1 and 1",
					h.rows.readCount(openRow.AuthorizationID), h.rows.readAtCount(openRow.AuthorizationID))
			}
			if len(h.diffLines()) != 0 {
				t.Fatalf("unexpected diff lines: %v", h.diffLines())
			}
		})
	})

	t.Run("open_at_arrival_but_wrong_pricing_remains_differs", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = settledRow
			h.rows.hookAt = func(_ context.Context, _ string, _ time.Time) (store.SettleRow, bool, error) {
				return openRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(wrongBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRefuseVsAccept {
				t.Fatalf("reverse race with wrong pricing: got %+v, want differs/%s", ev, hbDiffRefuseVsAccept)
			}
			diffs := h.diffLines()
			if len(diffs) != 1 || strings.Contains(diffs[0], "reread=failed") {
				t.Fatalf("diff lines = %v", diffs)
			}
		})
	})

	t.Run("already_settled_at_arrival_remains_differs", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			h.rows.by[openRow.AuthorizationID] = settledRow
			h.rows.hookAt = func(_ context.Context, _ string, _ time.Time) (store.SettleRow, bool, error) {
				return settledRow, true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "differs" || ev.diffClass != hbDiffRefuseVsAccept {
				t.Fatalf("already settled at arrival: got %+v, want differs/%s", ev, hbDiffRefuseVsAccept)
			}
			if len(h.diffLines()) != 1 {
				t.Fatalf("expected 1 diff line, got %v", h.diffLines())
			}
		})
	})
}

// TestHeartbeatInvalidatedFlightNotJoinable holds Part 2 Decision 4: calling
// forget removes an in-flight read from the joinable flight table at once so a
// later caller starts its own read rather than joining the invalidated one,
// while callers already waiting still finish through reconciliation.
func TestHeartbeatInvalidatedFlightNotJoinable(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	openRow := acceptVec.Row.toSettleRow(t)
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	settledRow := cloneSettledVectorRowWithID(t, settledVec.Row.toSettleRow(t), openRow.AuthorizationID)

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{})
		flight1Entered := make(chan struct{})
		releaseFlight1 := make(chan struct{})
		flight2Started := make(chan struct{})
		var reads atomic.Int32
		h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
			n := reads.Add(1)
			switch n {
			case 1:
				close(flight1Entered)
				<-releaseFlight1
				return openRow, true, nil
			case 2:
				close(flight2Started)
				return settledRow, true, nil
			default:
				return settledRow, true, nil
			}
		}
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set(heartbeatRefusalByHeader, "python")
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
		})

		done1 := make(chan struct{})
		go func() {
			defer close(done1)
			h.sendSigned(acceptVec.RequestBody)
		}()
		<-flight1Entered

		// Another heartbeat reports terminal -> invalidates flight 1.
		h.edge.heartbeats.cache.forget(openRow.AuthorizationID)

		// A later caller must start flight 2 immediately instead of joining flight 1.
		done2 := make(chan struct{})
		go func() {
			defer close(done2)
			h.sendSigned(acceptVec.RequestBody)
		}()
		<-flight2Started
		<-done2
		ev2 := h.waitEnd()
		if ev2.end != "same" {
			t.Fatalf("second caller after invalidation: got %+v, want same (fresh settled read)", ev2)
		}

		// Now release flight 1: its already-waiting caller gets stale openRow and
		// reconciles to row_changed via the strong re-read.
		close(releaseFlight1)
		<-done1
		ev1 := h.waitEnd()
		if ev1.end != "row_changed" {
			t.Fatalf("first caller on invalidated flight: got %+v, want row_changed", ev1)
		}
		if len(h.diffLines()) != 0 || h.edge.heartbeats.cache.len() != 0 {
			t.Fatalf("diffs=%v cache=%d", h.diffLines(), h.edge.heartbeats.cache.len())
		}
	})
}

type oneByteReader struct {
	data []byte
	pos  int
}

func (r *oneByteReader) Read(p []byte) (int, error) {
	if r.pos >= len(r.data) {
		return 0, io.EOF
	}
	if len(p) == 0 {
		return 0, nil
	}
	p[0] = r.data[r.pos]
	r.pos++
	return 1, nil
}

func (r *oneByteReader) Close() error { return nil }

// TestHeartbeatBusyPathDropsCacheOnNonAccept holds Part 2 Decision 5: when no
// comparison slot is free, Python's response status is still observed (status
// only, without buffering the response body), any non-200 status drops the
// authorization's cached row, and 200 leaves it warm, all counted failed.busy.
func TestHeartbeatBusyPathDropsCacheOnNonAccept(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	bubble.Test(t, func(t *testing.T) {
		var respBodyType atomic.Value
		h := newHeartbeatHarness(t, hbOpts{atOnce: 1})
		// Wrap proxy ModifyResponse check via custom upstream response body tracking.
		h.rows.by[row.AuthorizationID] = row
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(okBody))
		})

		warmCache := func() {
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("warm cache: %+v", ev)
			}
			h.waitInflight()
			if h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("cache len after warm = %d, want 1", h.edge.heartbeats.cache.len())
			}
		}

		// 1. Busy + 200 accept: keeps cached row warm, counted failed.busy.
		warmCache()
		readsBefore := h.rows.totalReads()
		sl := h.edge.heartbeats.acquireSlot()
		h.sendSigned(vec.RequestBody)
		if ev := h.waitEnd(); ev.end != "failed.busy" {
			t.Fatalf("busy 200: %+v", ev)
		}
		h.waitInflight()
		if h.edge.heartbeats.cache.len() != 1 {
			t.Fatalf("busy 200 evicted cache: len=%d", h.edge.heartbeats.cache.len())
		}
		sl.release()
		// Next heartbeat uses the still-warm cache without reading Spanner.
		h.sendSigned(vec.RequestBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("post-busy-200: %+v", ev)
		}
		h.waitInflight()
		if h.rows.totalReads() != readsBefore {
			t.Fatalf("reads increased after busy 200: %d -> %d", readsBefore, h.rows.totalReads())
		}

		// 2. Busy + owner 409 already_terminal: drops cached row without wrapping response body.
		origModify := h.edge.proxy.ModifyResponse
		h.edge.proxy.ModifyResponse = func(resp *http.Response) error {
			err := origModify(resp)
			_, isTap := resp.Body.(*settleTap)
			respBodyType.Store(isTap)
			return err
		}
		sl = h.edge.heartbeats.acquireSlot()
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set(heartbeatRefusalByHeader, "owner")
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
		})
		rec := h.sendSigned(vec.RequestBody)
		if rec.Code != http.StatusConflict {
			t.Fatalf("busy 409 status = %d", rec.Code)
		}
		if ev := h.waitEnd(); ev.end != "failed.busy" {
			t.Fatalf("busy 409: %+v", ev)
		}
		h.waitInflight()
		if isTap, _ := respBodyType.Load().(bool); isTap {
			t.Fatal("busy path wrapped response body in settleTap instead of status-only observation")
		}
		if h.edge.heartbeats.cache.len() != 0 {
			t.Fatalf("busy 409 left stale row in cache: len=%d", h.edge.heartbeats.cache.len())
		}
		h.edge.proxy.ModifyResponse = origModify
		sl.release()

		// 3. Busy + retryable 503 with authorization_id placed AFTER nested usage
		// and streamed one byte at a time with unicode escape + whitespace.
		warmCache()
		sl = h.edge.heartbeats.acquireSlot()
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(pythonOwnerRetryBody()))
		})
		escapedID := `  \u0067` + row.AuthorizationID[1:] + `  `
		reordered := fmt.Sprintf(`{"usage":{"input_tokens":10,"note":"with } and ,"},"seq":1,"authorization_id":"%s","stream":true}`, escapedID)
		req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, &oneByteReader{data: []byte(reordered)})
		req.ContentLength = -1
		req.Header.Set(TokenHeader, hbTestToken)
		req.Header.Set("Content-Type", "application/json")
		h.edge.ServeHTTP(httptest.NewRecorder(), req)
		if ev := h.waitEnd(); ev.end != "failed.busy" {
			t.Fatalf("busy 503: %+v", ev)
		}
		h.waitInflight()
		if h.edge.heartbeats.cache.len() != 0 {
			t.Fatalf("busy 503 left stale row in cache: len=%d", h.edge.heartbeats.cache.len())
		}
		sl.release()

		// Next non-busy heartbeat must re-read Spanner.
		readsBefore = h.rows.totalReads()
		warmCache()
		if h.rows.totalReads() != readsBefore+1 {
			t.Fatalf("expected fresh Spanner read after busy eviction: %d -> %d", readsBefore, h.rows.totalReads())
		}
	})
}

// TestHeartbeatBusyNonAcceptDropsEveryRow holds the busy path: the edge reads
// nothing of a heartbeat it has no slot for, so an answer from Python that is
// not an accept drops every cached row and invalidates every read in progress,
// whatever the body says and however it is sent.
func TestHeartbeatBusyNonAcceptDropsEveryRow(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	rowA := cloneVectorRowWithID(t, baseRow, "gwa-busy-a")
	rowB := cloneVectorRowWithID(t, baseRow, "gwa-busy-b")
	rowC := cloneVectorRowWithID(t, baseRow, "gwa-busy-c")
	settledC := cloneSettledVectorRowWithID(t, heartbeatVectorNamed(t, "refuse_settled_row").Row.toSettleRow(t), rowC.AuthorizationID)
	bodyA := cloneVectorBodyWithID(vec.RequestBody, baseRow.AuthorizationID, rowA.AuthorizationID, 1)
	bodyB := cloneVectorBodyWithID(vec.RequestBody, baseRow.AuthorizationID, rowB.AuthorizationID, 1)
	bodyC := cloneVectorBodyWithID(vec.RequestBody, baseRow.AuthorizationID, rowC.AuthorizationID, 1)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	runForgetAllCase := func(t *testing.T, body string, chunked bool) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{atOnce: 2})
			h.rows.by[rowA.AuthorizationID] = rowA
			h.rows.by[rowB.AuthorizationID] = rowB
			h.rows.by[rowC.AuthorizationID] = rowC
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})

			// Warm rows A and B.
			h.sendSigned(bodyA)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("warm A: %+v", ev)
			}
			h.sendSigned(bodyB)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("warm B: %+v", ev)
			}
			h.waitInflight()
			if h.edge.heartbeats.cache.len() != 2 {
				t.Fatalf("cache len = %d, want 2", h.edge.heartbeats.cache.len())
			}

			// Start an in-flight read on row C (occupying slot 1 of 2), paused in hook.
			flight1Entered := make(chan struct{})
			releaseFlight1 := make(chan struct{})
			flight2Started := make(chan struct{})
			var readsC atomic.Int32
			h.rows.hook = func(_ context.Context, id string) (store.SettleRow, bool, error) {
				if id != rowC.AuthorizationID {
					return h.rows.by[id], true, nil
				}
				if readsC.Add(1) == 1 {
					close(flight1Entered)
					<-releaseFlight1
					return rowC, true, nil
				}
				close(flight2Started)
				return settledC, true, nil
			}
			doneC1 := make(chan struct{})
			go func() {
				defer close(doneC1)
				h.sendSigned(bodyC)
			}()
			<-flight1Entered
			// Flight 1's own request has had Python's accept before the upstream
			// changes, so only the drop can keep its row out of the cache.
			<-doneC1

			// Occupy slot 2 so the edge is now busy.
			sl := h.edge.heartbeats.acquireSlot()
			if sl == nil {
				t.Fatal("expected second slot to be free")
			}

			// Send the busy request; upstream returns 409.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "owner")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			var req *http.Request
			if chunked {
				req = httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, &oneByteReader{data: []byte(body)})
				req.ContentLength = -1
			} else {
				req = httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(body))
			}
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			h.edge.ServeHTTP(httptest.NewRecorder(), req)
			if ev := h.waitEnd(); ev.end != "failed.busy" {
				t.Fatalf("busy: %+v", ev)
			}

			// Every cached row (A and B) must have been dropped.
			if got := h.edge.heartbeats.cache.len(); got != 0 {
				t.Fatalf("cache len after busy non-accept = %d, want 0", got)
			}

			// Release slot 2: a fresh request for C must start flight 2 immediately
			// instead of joining flight 1, proving flight 1 was invalidated.
			sl.release()
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			doneC2 := make(chan struct{})
			go func() {
				defer close(doneC2)
				h.sendSigned(bodyC)
			}()
			<-flight2Started
			<-doneC2
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("C2 after flight invalidation: %+v, want same", ev)
			}

			// Now release flight 1: it must NOT insert stale rowC into the cache.
			close(releaseFlight1)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("C1 after its flight was invalidated: %+v, want same", ev)
			}
			h.waitInflight()
			if got := h.edge.heartbeats.cache.len(); got != 0 {
				t.Fatalf("invalidated flight repopulated cache: len=%d", got)
			}
		})
	}

	paddedA := strings.Replace(bodyA, `"`+rowA.AuthorizationID+`"`, `"`+strings.Repeat(" ", 2048)+rowA.AuthorizationID+`"`, 1)
	for _, tc := range []struct {
		name    string
		body    string
		chunked bool
	}{
		{"a_well_formed_body", bodyA, false},
		{"the_id_after_2048_spaces", paddedA, true},
		{"the_key_twice", `{"authorization_id":"gwa-decoy","authorization_id":"` + rowA.AuthorizationID + `","seq":1,"stream":true}`, false},
		{"a_body_cut_short", `{"authorization_id":"` + rowA.AuthorizationID + `","seq":1`, true},
		{"no_id", `{"seq":1,"stream":true}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			runForgetAllCase(t, tc.body, tc.chunked)
		})
	}
}

// TestHeartbeatSlotAvailabilityWaitsForCompareExit holds Part 2 Decision 7:
// receiving the end event inside finish happens before the deferred slot
// release, so a test must wait for the comparison goroutine to finish before
// asserting the slot is free.
func TestHeartbeatSlotAvailabilityWaitsForCompareExit(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	bubble.Test(t, func(t *testing.T) {
		h := newHeartbeatHarness(t, hbOpts{atOnce: 1})
		h.rows.by[row.AuthorizationID] = row
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			_, _ = w.Write([]byte(okBody))
		})
		enteredRelease := make(chan struct{})
		allowRelease := make(chan struct{})
		compareExited := make(chan struct{})
		h.edge.heartbeats.beforeSlotRelease = func() {
			close(enteredRelease)
			<-allowRelease
		}
		h.edge.heartbeats.compareDone = func() {
			close(compareExited)
		}

		h.sendSigned(vec.RequestBody)
		ev := h.waitEnd()
		if ev.end != "same" {
			t.Fatalf("got %+v, want same", ev)
		}
		<-enteredRelease
		// End event already arrived, yet deferred slot release has not run yet.
		if sl := h.edge.heartbeats.acquireSlot(); sl != nil {
			sl.release()
			t.Fatal("slot unexpectedly free before deferred release ran")
		}
		close(allowRelease)
		<-compareExited
		h.waitInflight()

		sl := h.edge.heartbeats.acquireSlot()
		if sl == nil {
			t.Fatal("slot still unavailable after comparison goroutine exited")
		}
		sl.release()
	})
}

type steppedHeartbeatSink struct {
	entering chan string
	proceed  chan struct{}
	mu       sync.Mutex
	lines    []string
}

func newSteppedHeartbeatSink() *steppedHeartbeatSink {
	return &steppedHeartbeatSink{
		entering: make(chan string),
		proceed:  make(chan struct{}),
	}
}

func (s *steppedHeartbeatSink) writeLine(line string) {
	s.entering <- line
	<-s.proceed
	s.mu.Lock()
	s.lines = append(s.lines, line)
	s.mu.Unlock()
}

func (s *steppedHeartbeatSink) snapshot() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.lines...)
}

// TestHeartbeatShutdownOrderAndCtxSkip holds the heartbeats' shutdown order:
// the difference lines and then the final period and last=1 totals lines go
// through one writer goroutine in queued order; an already-ended ctx on a
// healthy sink still writes the final period and last=1 totals; once ctx has
// ended, at any point, the writer starts no further queued difference line and
// writes the final pair next with their counts whole; and the minute's lines,
// written by the minute worker itself, never wait in the queue.
func TestHeartbeatShutdownOrderAndCtxSkip(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	okBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	diffBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, "999999")

	t.Run("last_1_is_last_after_every_diff_with_stepped_sink", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			sink := newSteppedHeartbeatSink()
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) { sink.writeLine("<3>" + line) },
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				sink.writeLine(fmt.Sprintf(format, args...))
			}
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(diffBody))
			})

			// Send 3 differing heartbeats; pause diff #1 inside the stepped sink
			// so diffs #2 and #3 queue behind it before shutdown starts.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 1: got %+v", ev)
			}
			got1 := <-sink.entering
			if !strings.HasPrefix(got1, hbDiffPref) {
				t.Fatalf("line 1 = %q, want heartbeat diff", got1)
			}
			for i := 2; i <= 3; i++ {
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "differs" {
					t.Fatalf("req %d: got %+v", i, ev)
				}
			}
			h.waitInflight()

			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				h.edge.WaitHeartbeats(context.Background())
			}()
			synctest.Wait()

			select {
			case <-waitDone:
				t.Fatal("WaitHeartbeats returned before stepped sink wrote last=1")
			default:
			}

			// Step diff #1 -> diff #2 -> diff #3 -> period -> last=1 totals.
			sink.proceed <- struct{}{}
			got2 := <-sink.entering
			if !strings.HasPrefix(got2, hbDiffPref) {
				t.Fatalf("line 2 = %q, want heartbeat diff before totals", got2)
			}
			sink.proceed <- struct{}{}
			got3 := <-sink.entering
			if !strings.HasPrefix(got3, hbDiffPref) {
				t.Fatalf("line 3 = %q, want heartbeat diff before totals", got3)
			}
			sink.proceed <- struct{}{}
			got4 := <-sink.entering
			if !strings.HasPrefix(got4, "fastpath edge heartbeats: ") {
				t.Fatalf("line 4 = %q, want final period line", got4)
			}
			sink.proceed <- struct{}{}
			got5 := <-sink.entering
			if !strings.HasPrefix(got5, heartbeatsTotalPrefix) ||
				!strings.Contains(got5, " last=1 ") ||
				!strings.Contains(got5, `totals={"arrived":3,"differs":3}`) {
				t.Fatalf("line 5 = %q, want last=1 totals with arrived=3 differs=3", got5)
			}
			select {
			case <-waitDone:
				t.Fatal("WaitHeartbeats returned before last=1 write finished")
			default:
			}
			sink.proceed <- struct{}{}
			<-waitDone

			// No further lines may be written after last=1, even if flush or writeDiffLine is called.
			h.edge.heartbeats.writeDiffLine("fastpath.heartbeat_differs late")
			h.edge.heartbeats.flush(true)
			synctest.Wait()

			lines := sink.snapshot()
			if len(lines) != 5 {
				t.Fatalf("wrote %d lines, want 5: %v", len(lines), lines)
			}
			if !strings.Contains(lines[4], " last=1 ") {
				t.Fatalf("last line is not last=1: %v", lines)
			}
		})
	})

	t.Run("ctx_already_ended_still_writes_final_period_and_totals_on_healthy_sink", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			sink := newSteppedHeartbeatSink()
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) { sink.writeLine("<3>" + line) },
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				sink.writeLine(fmt.Sprintf(format, args...))
			}
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("got %+v, want same", ev)
			}
			h.waitInflight()

			endedCtx, cancel := context.WithCancel(context.Background())
			cancel()

			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				h.edge.WaitHeartbeats(endedCtx)
			}()

			gotPeriod := <-sink.entering
			if !strings.HasPrefix(gotPeriod, "fastpath edge heartbeats: arrived=1 ") {
				t.Fatalf("line 1 = %q, want final period line", gotPeriod)
			}
			select {
			case <-waitDone:
				t.Fatal("WaitHeartbeats returned on expired ctx before period line finished")
			default:
			}
			sink.proceed <- struct{}{}

			gotTotal := <-sink.entering
			if !strings.HasPrefix(gotTotal, heartbeatsTotalPrefix) ||
				!strings.Contains(gotTotal, " last=1 ") ||
				!strings.Contains(gotTotal, `totals={"arrived":1,"same":1}`) {
				t.Fatalf("line 2 = %q, want last=1 totals with arrived=1 same=1", gotTotal)
			}
			select {
			case <-waitDone:
				t.Fatal("WaitHeartbeats returned on expired ctx before last=1 finished")
			default:
			}
			sink.proceed <- struct{}{}
			<-waitDone

			if lines := sink.snapshot(); len(lines) != 2 {
				t.Fatalf("wrote %d lines, want 2: %v", len(lines), lines)
			}
		})
	})

	t.Run("ctx_ends_while_diffs_queued_skips_queued_diffs_and_writes_whole_totals", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			sink := newSteppedHeartbeatSink()
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) { sink.writeLine("<3>" + line) },
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				sink.writeLine(fmt.Sprintf(format, args...))
			}
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(diffBody))
			})

			// 4 differing heartbeats: diff #1 pauses in the sink while diffs #2..#4 wait in the queue.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 1: got %+v", ev)
			}
			got1 := <-sink.entering
			if !strings.HasPrefix(got1, hbDiffPref) {
				t.Fatalf("line 1 = %q, want heartbeat diff", got1)
			}
			for i := 2; i <= 4; i++ {
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "differs" {
					t.Fatalf("req %d: got %+v", i, ev)
				}
			}
			h.waitInflight()

			shutdownCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				h.edge.WaitHeartbeats(shutdownCtx)
			}()
			synctest.Wait()

			// Expire shutdownCtx while diff #1 is still paused in the sink.
			time.Sleep(2 * time.Second)
			synctest.Wait()
			select {
			case <-waitDone:
				t.Fatal("WaitHeartbeats returned before last=1 was written")
			default:
			}

			// Release diff #1: diffs #2..#4 must be skipped and period + last=1 written next.
			sink.proceed <- struct{}{}
			gotPeriod := <-sink.entering
			if !strings.HasPrefix(gotPeriod, "fastpath edge heartbeats: arrived=4 ") ||
				!strings.Contains(gotPeriod, `ends={"differs":4}`) {
				t.Fatalf("line 2 = %q, want final period line with arrived=4 (queued diffs skipped)", gotPeriod)
			}
			sink.proceed <- struct{}{}

			gotTotal := <-sink.entering
			if !strings.HasPrefix(gotTotal, heartbeatsTotalPrefix) ||
				!strings.Contains(gotTotal, " last=1 ") ||
				!strings.Contains(gotTotal, `totals={"arrived":4,"differs":4}`) {
				t.Fatalf("line 3 = %q, want last=1 totals with whole counts arrived=4 differs=4", gotTotal)
			}
			sink.proceed <- struct{}{}
			<-waitDone

			lines := sink.snapshot()
			if len(lines) != 3 {
				t.Fatalf("wrote %d lines, want 3 (diff #1, period, last=1): %v", len(lines), lines)
			}
		})
	})

	t.Run("ctx_ending_as_a_diff_line_returns_skips_the_next_queued_diff", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			shutdownCtx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var mu sync.Mutex
			var lines []string
			first := true
			entered := make(chan struct{})
			release := make(chan struct{})
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) {
					mu.Lock()
					isFirst := first
					first = false
					lines = append(lines, "<3>"+line)
					mu.Unlock()
					if isFirst {
						close(entered)
						<-release
						// The context ends in the writer's own goroutine, just
						// before this line's write returns.
						cancel()
					}
				},
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				mu.Lock()
				lines = append(lines, fmt.Sprintf(format, args...))
				mu.Unlock()
			}
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(diffBody))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 1: got %+v", ev)
			}
			<-entered
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 2: got %+v", ev)
			}
			h.waitInflight()

			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				h.edge.WaitHeartbeats(shutdownCtx)
			}()
			synctest.Wait()
			close(release)
			<-waitDone

			mu.Lock()
			got := append([]string(nil), lines...)
			mu.Unlock()
			if len(got) != 3 || !strings.HasPrefix(got[0], hbDiffPref) ||
				!strings.HasPrefix(got[1], "fastpath edge heartbeats: arrived=2 ") ||
				!strings.HasPrefix(got[2], heartbeatsTotalPrefix) || !strings.Contains(got[2], " last=1 ") ||
				!strings.Contains(got[2], `totals={"arrived":2,"differs":2}`) {
				t.Fatalf("lines = %v, want difference 1, the final period line and last=1 totals", got)
			}
		})
	})

	t.Run("ctx_ended_while_a_row_read_unwinds_skips_the_queued_diff", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var mu sync.Mutex
			var lines []string
			first := true
			entered := make(chan struct{})
			release := make(chan struct{})
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) {
					mu.Lock()
					isFirst := first
					first = false
					lines = append(lines, "<3>"+line)
					mu.Unlock()
					if isFirst {
						close(entered)
						<-release
					}
				},
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				mu.Lock()
				lines = append(lines, fmt.Sprintf(format, args...))
				mu.Unlock()
			}
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(diffBody))
			})
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 1: got %+v", ev)
			}
			<-entered
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 2: got %+v", ev)
			}
			h.waitInflight()

			// A row read is still unwinding when the shutdown begins with a
			// context that has already ended.
			h.edge.heartbeats.readWG.Add(1)
			endedCtx, cancel := context.WithCancel(context.Background())
			cancel()
			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				h.edge.WaitHeartbeats(endedCtx)
			}()
			synctest.Wait()
			// Difference 1 returns before the read has unwound and before the
			// last=1 pair is queued: difference 2 must not be started.
			close(release)
			synctest.Wait()
			h.edge.heartbeats.readWG.Done()
			<-waitDone

			mu.Lock()
			got := append([]string(nil), lines...)
			mu.Unlock()
			if len(got) != 3 || !strings.HasPrefix(got[0], hbDiffPref) ||
				!strings.HasPrefix(got[1], "fastpath edge heartbeats: arrived=2 ") ||
				!strings.HasPrefix(got[2], heartbeatsTotalPrefix) || !strings.Contains(got[2], " last=1 ") ||
				!strings.Contains(got[2], `totals={"arrived":2,"differs":2}`) {
				t.Fatalf("lines = %v, want difference 1, the final period line and last=1 totals", got)
			}
		})
	})

	t.Run("minute_lines_do_not_queue_behind_a_paused_sink", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			sink := newSteppedHeartbeatSink()
			h := newHeartbeatHarness(t, hbOpts{
				logDiff: func(line string) { sink.writeLine("<3>" + line) },
			})
			h.edge.heartbeats.logf = func(format string, args ...any) {
				sink.writeLine(fmt.Sprintf(format, args...))
			}
			runCtx, stopRun := context.WithCancel(context.Background())
			runDone := make(chan struct{})
			go func() {
				defer close(runDone)
				h.edge.heartbeats.run(runCtx)
			}()
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(diffBody))
			})

			// Difference #1 pauses in the sink; #2 and #3 wait in the queue.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" {
				t.Fatalf("req 1: got %+v", ev)
			}
			if got := <-sink.entering; !strings.HasPrefix(got, hbDiffPref) {
				t.Fatalf("line 1 = %q, want heartbeat diff", got)
			}
			for i := 2; i <= 3; i++ {
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "differs" {
					t.Fatalf("req %d: got %+v", i, ev)
				}
			}
			h.waitInflight()

			// Five minutes pass while the sink holds difference #1: the minute
			// worker waits on the sink itself and queues nothing.
			time.Sleep(5 * time.Minute)
			synctest.Wait()
			h.edge.heartbeats.lineMu.Lock()
			queued := len(h.edge.heartbeats.lineQueue)
			h.edge.heartbeats.lineMu.Unlock()
			if queued != 2 {
				t.Fatalf("%d lines queued after five minutes, want the 2 differences only", queued)
			}

			// Release difference #1, then let every line through to last=1.
			sink.proceed <- struct{}{}
			stopRun()
			waitDone := make(chan struct{})
			go func() {
				defer close(waitDone)
				<-runDone
				h.edge.WaitHeartbeats(context.Background())
			}()
			for open := true; open; {
				select {
				case <-sink.entering:
					sink.proceed <- struct{}{}
				case <-waitDone:
					open = false
				}
			}
			lines := sink.snapshot()
			diffs := 0
			for _, l := range lines {
				if strings.HasPrefix(l, hbDiffPref) {
					diffs++
				}
			}
			last := lines[len(lines)-1]
			if diffs != 3 || !strings.HasPrefix(last, heartbeatsTotalPrefix) || !strings.Contains(last, " last=1 ") ||
				!strings.Contains(last, `totals={"arrived":3,"differs":3}`) {
				t.Fatalf("lines = %v, want the 3 differences and last=1 totals last", lines)
			}
		})
	})
}

type hbFakeAdmitter struct {
	mu    sync.Mutex
	calls []frontdoor.HeartbeatOf
	fn    func(ctx context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer
}

func (f *hbFakeAdmitter) Authorize(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
	return frontdoor.Authorized{Status: frontdoor.Busy}
}

func (f *hbFakeAdmitter) Heartbeat(ctx context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
	f.mu.Lock()
	f.calls = append(f.calls, hb)
	fn := f.fn
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, hb)
	}
	return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
}

func (f *hbFakeAdmitter) Refund(context.Context, frontdoor.RefundOf) frontdoor.TerminalAnswer {
	return frontdoor.TerminalAnswer{Status: frontdoor.Won}
}

func (f *hbFakeAdmitter) SettleByOwner(context.Context, frontdoor.SettleOf) (frontdoor.TerminalAnswer, string) {
	return frontdoor.TerminalAnswer{Status: frontdoor.Failed}, ""
}

func (f *hbFakeAdmitter) Disposition(context.Context, frontdoor.DispositionOf) frontdoor.DispositionAnswer {
	return frontdoor.DispositionAnswer{Status: frontdoor.Pending}
}

func (f *hbFakeAdmitter) Enabled(string) bool { return true }

func (f *hbFakeAdmitter) count() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.calls)
}

func (f *hbFakeAdmitter) last() frontdoor.HeartbeatOf {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls[len(f.calls)-1]
}

func hbBootHeadersForVector(h *hbHarness, name, body string, boot hbBootVector) map[string][]string {
	switch boot.State {
	case "verified":
		if boot.Kid == h.otherKid {
			return map[string][]string{BootHeader: {hbSignBoot(h.otherPrv, h.otherKid, heartbeatPath, []byte(body))}}
		}
		return map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))}}
	case "absent":
		return map[string][]string{}
	case "invalid":
		switch name {
		case "refuse_boot_repeated":
			sig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))
			return map[string][]string{BootHeader: {sig, sig}}
		case "refuse_boot_malformed":
			return map[string][]string{BootHeader: {"not-a-boot-header"}}
		case "refuse_boot_unknown_boot":
			h.boots.by = map[string]Boot{}
			return map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))}}
		case "refuse_boot_unverified_boot":
			b := h.boots.by[h.bootKid]
			b.Verified = false
			h.boots.by[h.bootKid] = b
			return map[string][]string{BootHeader: {hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))}}
		default:
			return map[string][]string{BootHeader: {hbSignBoot(h.otherPrv, h.bootKid, heartbeatPath, []byte(body))}}
		}
	default:
		return map[string][]string{}
	}
}

func hbAcceptedAnswer(deadline time.Time, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
	before := int64(0)
	if hb.GatewaySeq > 1 {
		before = 1
	}
	return frontdoor.HeartbeatAnswer{
		Status:   frontdoor.Accepted,
		Deadline: deadline,
		Hold: &frontdoor.HeartbeatHold{
			Before:   before,
			Counts:   hb.Counts.Clone(),
			Endpoint: hb.Endpoint,
		},
	}
}

func hbRequestHeaders(reqHeaders map[string]string, extra map[string][]string) map[string][]string {
	out := map[string][]string{}
	for k, vals := range extra {
		out[k] = append([]string(nil), vals...)
	}
	for k, v := range reqHeaders {
		out[k] = []string{v}
	}
	return out
}

func hbAssertWireReply(t *testing.T, status int, hdr http.Header, body string, exp hbVerdictExpect, omitted []string) {
	t.Helper()
	if status != exp.Status {
		t.Fatalf("status = %d, want %d (body=%s)", status, exp.Status, body)
	}
	if body != exp.ResponseBody {
		t.Fatalf("body = %q, want %q", body, exp.ResponseBody)
	}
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
			t.Fatalf("header %s has %d values (%v), want 1", k, len(vals), vals)
		}
		gotHeaders[lower] = vals[0]
	}
	if !maps.Equal(gotHeaders, exp.ResponseHeaders) {
		t.Fatalf("headers =\n%v\nwant:\n%v", gotHeaders, exp.ResponseHeaders)
	}
}

func hbAssertAnsweredReply(t *testing.T, rec *httptest.ResponseRecorder, exp hbVerdictExpect, omitted []string) {
	t.Helper()
	hbAssertWireReply(t, rec.Code, rec.Header(), rec.Body.String(), exp, omitted)
}

func hbAssertOwnerAsk(t *testing.T, got frontdoor.HeartbeatOf, want *hbOwnerAsk) {
	t.Helper()
	if want == nil {
		t.Fatal("expected non-nil owner_ask in vector")
	}
	if got.Envelope != want.Envelope {
		t.Fatalf("Envelope = %q, want %q", got.Envelope, want.Envelope)
	}
	if got.Row == nil {
		t.Fatal("Row is nil")
	}
	if got.Row.Admission != want.Row.Admission || got.Row.Lease != want.Row.Lease {
		t.Fatalf("Row = %+v, want %+v", *got.Row, want.Row)
	}
	wantEOL, err := time.Parse(time.RFC3339Nano, want.Row.EndOfLife)
	if err != nil {
		t.Fatalf("parse EndOfLife: %v", err)
	}
	if !got.Row.EndOfLife.Equal(wantEOL) {
		t.Fatalf("Row.EndOfLife = %s, want %s", got.Row.EndOfLife, wantEOL)
	}
	if got.GatewaySeq != want.GatewaySeq || hex.EncodeToString(got.Hash) != want.HashHex ||
		got.Usage != want.Usage || got.Running != want.Running ||
		got.EchoGranted != want.EchoGranted || string(got.Basis) != want.Basis ||
		got.Endpoint != want.Endpoint || got.Tell != want.Tell || got.Check {
		t.Fatalf("owner ask mismatch: got=%+v basis=%q want=%+v", got, string(got.Basis), *want)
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
	if !maps.Equal(gotCounts, want.Counts) {
		t.Fatalf("Counts = %v, want %v", gotCounts, want.Counts)
	}
}

func hbRowCopy(t *testing.T, base store.SettleRow, mut func(row *store.SettleRow, obj *pyjson.Object)) store.SettleRow {
	t.Helper()
	row := base
	tree, err := pyjson.Decode([]byte(base.Payload.StringVal))
	if err != nil {
		t.Fatalf("decode payload: %v", err)
	}
	obj, ok := tree.(pyjson.Object)
	if !ok {
		t.Fatalf("payload is %T, want object", tree)
	}
	mut(&row, &obj)
	canon, err := pyjson.Canonical(obj)
	if err != nil {
		t.Fatalf("canonical payload: %v", err)
	}
	row.Payload = spanner.NullString{StringVal: string(canon), Valid: true}
	if _, st := edgeheartbeat.ParseRow(row); st != edgeheartbeat.RowOK {
		t.Fatalf("mutated row did not parse as RowOK: status=%d", st)
	}
	return row
}

func hbSetObjectField(obj *pyjson.Object, key string, val any) {
	for i := range *obj {
		if (*obj)[i].Key == key {
			(*obj)[i].Value = val
			return
		}
	}
	*obj = append(*obj, pyjson.Member{Key: key, Value: val})
}

func hbRewriteRequestField(t *testing.T, body, key string, val any) string {
	t.Helper()
	tree, err := pyjson.Decode([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	obj := tree.(pyjson.Object)
	hbSetObjectField(&obj, key, val)
	out, err := pyjson.Dumps(obj, pyjson.Options{SortKeys: false, EnsureASCII: false})
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

// TestHeartbeatAnsweringVerdictVectors verifies that step 14 answers every
// open-row verdict vector from edge_heartbeats_v1.json with Python's exact
// status, middleware headers, and response body bytes, sends the exact owner
// heartbeat payload on accepts using the case's original fractional deadline,
// and passes unknown authorizations, settled rows, and missing boots through
// to Python with the request body intact.
func TestHeartbeatAnsweringVerdictVectors(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	sawAboveHalfMS := false
	for _, vc := range vf.VerdictCases {
		t.Run(vc.Name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				ws := "ws-made-up"
				if vc.RowFound && vc.Row != nil {
					ws = vc.Row.WorkspaceID
					if marks.HeldBack(vc.Row.AuthorizationID, marks.StepHeartbeatAnswers) {
						t.Fatalf("vector %s authorization %s is in step 14 held-back bucket", vc.Name, vc.Row.AuthorizationID)
					}
				}
				ownerDeadline, err := time.Parse(time.RFC3339Nano, vc.OwnerDeadline)
				if err != nil {
					t.Fatalf("parse owner_deadline %q: %v", vc.OwnerDeadline, err)
				}
				if vc.Expect.Accepted && ownerDeadline.Nanosecond()%1_000_000 > 500_000 {
					sawAboveHalfMS = true
				}
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return hbAcceptedAnswer(ownerDeadline, hb)
					},
				}
				hbEnabled := vc.HeartbeatEnabled
				typedRecs := vc.TypedRecords
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{ws},
					admitter:         adm,
					heartbeatEnabled: &hbEnabled,
					typedRecords:     &typedRecs,
					endpoints:        vc.CatalogEndpoints,
				})
				if vc.RowFound && vc.Row != nil {
					row := vc.Row.toSettleRow(t)
					h.rows.by[row.AuthorizationID] = row
				}
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if !bytes.Equal(body, []byte(vc.RequestBody)) {
						t.Errorf("forwarded body mismatch: got %q, want %q", body, vc.RequestBody)
					}
					for k, v := range vc.Expect.ResponseHeaders {
						w.Header().Set(k, v)
					}
					w.WriteHeader(vc.Expect.Status)
					_, _ = w.Write([]byte(vc.Expect.ResponseBody))
				})

				hdrs := hbRequestHeaders(vc.RequestHeaders, hbBootHeadersForVector(h, vc.Name, vc.RequestBody, vc.Boot))
				rec := h.send(heartbeatPath, vc.RequestBody, hdrs)
				ev := h.waitEnd()

				if !vc.RowFound || (vc.Row != nil && vc.Row.Settled) {
					if h.upstreamCount() != 1 || adm.count() != 0 {
						t.Fatalf("pass-through case %s: upstream=%d owner=%d, want 1 and 0", vc.Name, h.upstreamCount(), adm.count())
					}
					if ev.end != "same" || rec.Code != vc.Expect.Status || rec.Body.String() != vc.Expect.ResponseBody {
						t.Fatalf("pass-through case %s: ev=%+v code=%d body=%s", vc.Name, ev, rec.Code, rec.Body.String())
					}
					return
				}
				if vc.Name == "refuse_boot_unknown_boot" {
					if h.upstreamCount() != 1 || adm.count() != 0 {
						t.Fatalf("missing boot: upstream=%d owner=%d, want 1 and 0", h.upstreamCount(), adm.count())
					}
					if ev.end != "passed.boot_missing" || h.edge.heartbeats.cache.len() != 0 {
						t.Fatalf("missing boot: ev=%+v cache=%d, want passed.boot_missing and 0", ev, h.edge.heartbeats.cache.len())
					}
					hbAssertAnsweredReply(t, rec, vc.Expect, vf.OmittedResponseHeaders)
					return
				}

				if h.upstreamCount() != 0 {
					t.Fatalf("answered heartbeat reached Python %d times", h.upstreamCount())
				}
				hbAssertAnsweredReply(t, rec, vc.Expect, vf.OmittedResponseHeaders)
				if vc.Expect.Accepted {
					if adm.count() != 1 {
						t.Fatalf("owner calls = %d, want 1", adm.count())
					}
					hbAssertOwnerAsk(t, adm.last(), vc.Expect.OwnerAsk)
					if ev.end != "answered.accepted" {
						t.Fatalf("end = %q, want answered.accepted", ev.end)
					}
				} else {
					if adm.count() != 0 {
						t.Fatalf("pre-owner refusal called owner %d times", adm.count())
					}
					if wantEnd := "answered." + vc.Expect.Reason; ev.end != wantEnd {
						t.Fatalf("end = %q, want %q", ev.end, wantEnd)
					}
				}
			})
		})
	}
	if !sawAboveHalfMS {
		t.Fatal("expected at least one accepted verdict case with a fractional deadline above the half millisecond")
	}
}

// TestHeartbeatAnsweringStreamVectors runs every multi-step stream vector in
// edge_heartbeats_v1.json through Edge.ServeHTTP with an owner enforcing the
// hold rules, checking exact Python bytes, middleware headers, owner payloads,
// fractional deadline flooring, row cache reuse, and passing cached open-row
// refusals through to Python while dropping the cache entry.
func TestHeartbeatAnsweringStreamVectors(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	if len(vf.StreamCases) == 0 {
		t.Fatal("expected stream_cases in edge_heartbeats_v1.json")
	}
	sawAboveHalfMS := false
	sawReplayDistinctDeadline := false
	for _, sc := range vf.StreamCases {
		t.Run(sc.Name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				if marks.HeldBack(sc.Row.AuthorizationID, marks.StepHeartbeatAnswers) {
					t.Fatalf("stream %s authorization %s is in step 14 held-back bucket", sc.Name, sc.Row.AuthorizationID)
				}
				var (
					lastSeq       int64
					lastHash      []byte
					firstEndpoint string
					lastCounts    record.Counts
					lastDeadline  time.Time
					stepDeadline  time.Time
				)
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						if lastSeq == 0 {
							if hb.GatewaySeq != 1 {
								return frontdoor.HeartbeatAnswer{
									Status: frontdoor.Rejected,
									Hold:   &frontdoor.HeartbeatHold{Before: 0, Rule: ownerRuleEndpointMismatch},
								}
							}
							lastSeq = hb.GatewaySeq
							lastHash = slices.Clone(hb.Hash)
							firstEndpoint = hb.Endpoint
							lastCounts = *hb.Counts
							lastDeadline = stepDeadline
							return frontdoor.HeartbeatAnswer{
								Status:   frontdoor.Accepted,
								Deadline: lastDeadline,
								Hold:     &frontdoor.HeartbeatHold{Before: 0, Counts: lastCounts.Clone(), Endpoint: firstEndpoint},
							}
						}
						if hb.GatewaySeq < lastSeq {
							return frontdoor.HeartbeatAnswer{
								Status: frontdoor.Stale,
								Hold:   &frontdoor.HeartbeatHold{Before: lastSeq, Rule: ownerRuleStaleSeq},
							}
						}
						if hb.GatewaySeq == lastSeq {
							if bytes.Equal(hb.Hash, lastHash) {
								return frontdoor.HeartbeatAnswer{
									Status:   frontdoor.Accepted,
									Deadline: lastDeadline,
									Hold:     &frontdoor.HeartbeatHold{Before: lastSeq, Counts: lastCounts.Clone(), Endpoint: firstEndpoint},
								}
							}
							return frontdoor.HeartbeatAnswer{
								Status: frontdoor.Stale,
								Hold:   &frontdoor.HeartbeatHold{Before: lastSeq, Rule: ownerRuleStaleSeq},
							}
						}
						if hb.Endpoint != firstEndpoint {
							return frontdoor.HeartbeatAnswer{
								Status: frontdoor.Rejected,
								Hold:   &frontdoor.HeartbeatHold{Before: lastSeq, Rule: ownerRuleEndpointMismatch},
							}
						}
						c := *hb.Counts
						if c.InputTokens < lastCounts.InputTokens ||
							c.OutputTokens < lastCounts.OutputTokens ||
							c.CacheReadInputTokens < lastCounts.CacheReadInputTokens ||
							c.CacheCreationInputTokens < lastCounts.CacheCreationInputTokens ||
							c.PriceTierInputTokens < lastCounts.PriceTierInputTokens ||
							c.ReasoningTokens < lastCounts.ReasoningTokens {
							return frontdoor.HeartbeatAnswer{
								Status: frontdoor.Rejected,
								Hold:   &frontdoor.HeartbeatHold{Before: lastSeq, Rule: ownerRuleUsageRegression},
							}
						}
						before := lastSeq
						lastSeq = hb.GatewaySeq
						lastHash = slices.Clone(hb.Hash)
						lastCounts = c
						lastDeadline = stepDeadline
						return frontdoor.HeartbeatAnswer{
							Status:   frontdoor.Accepted,
							Deadline: lastDeadline,
							Hold:     &frontdoor.HeartbeatHold{Before: before, Counts: lastCounts.Clone(), Endpoint: firstEndpoint},
						}
					},
				}

				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{sc.Row.WorkspaceID},
					admitter:         adm,
					endpoints:        sc.CatalogEndpoints,
				})
				row := sc.Row.toSettleRow(t)
				h.rows.by[row.AuthorizationID] = row

				ownerCalls := 0
				upstreamCalls := 0
				for i, step := range sc.Steps {
					stepDeadline, err = time.Parse(time.RFC3339Nano, step.OwnerDeadline)
					if err != nil {
						t.Fatalf("step %d (%s): parse owner_deadline %q: %v", i, step.Name, step.OwnerDeadline, err)
					}
					isReplay := step.Expect.Accepted && lastSeq > 0 &&
						step.Expect.Seq == lastSeq && step.Expect.CanonicalHash == hex.EncodeToString(lastHash)
					var origExpiryMS int64
					if isReplay {
						origExpiryMS = lastDeadline.UnixMilli()
						if stepDeadline.UnixMilli() == origExpiryMS {
							t.Fatalf("step %d (%s): replay candidate deadline %s matches original %s",
								i, step.Name, step.OwnerDeadline, lastDeadline.Format(time.RFC3339Nano))
						}
					} else if step.Expect.Accepted && stepDeadline.Nanosecond()%1_000_000 > 500_000 {
						sawAboveHalfMS = true
					}
					wantStep := step
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(wantStep.RequestBody)) {
							t.Errorf("step %d (%s) forwarded body mismatch: got %q, want %q", i, wantStep.Name, body, wantStep.RequestBody)
						}
						for k, v := range wantStep.Expect.ResponseHeaders {
							w.Header().Set(k, v)
						}
						w.WriteHeader(wantStep.Expect.Status)
						_, _ = w.Write([]byte(wantStep.Expect.ResponseBody))
					})
					hdrs := hbRequestHeaders(step.RequestHeaders, hbBootHeadersForVector(h, step.Name, step.RequestBody, step.Boot))
					rec := h.send(heartbeatPath, step.RequestBody, hdrs)
					ev := h.waitEnd()
					hbAssertAnsweredReply(t, rec, step.Expect, vf.OmittedResponseHeaders)
					if isReplay {
						var gotReply struct {
							ExpiresAtMS int64 `json:"expires_at_ms"`
						}
						if err := json.Unmarshal(rec.Body.Bytes(), &gotReply); err != nil {
							t.Fatalf("step %d (%s): unmarshal replay reply: %v", i, step.Name, err)
						}
						if gotReply.ExpiresAtMS != origExpiryMS || gotReply.ExpiresAtMS == stepDeadline.UnixMilli() {
							t.Fatalf("step %d (%s): replay expires_at_ms = %d, want original %d (candidate %d)",
								i, step.Name, gotReply.ExpiresAtMS, origExpiryMS, stepDeadline.UnixMilli())
						}
						sawReplayDistinctDeadline = true
					}
					if step.Expect.OwnerAsk != nil {
						if h.upstreamCount() != upstreamCalls {
							t.Fatalf("step %d (%s): reached Python %d times, want %d", i, step.Name, h.upstreamCount(), upstreamCalls)
						}
						ownerCalls++
						if adm.count() != ownerCalls {
							t.Fatalf("step %d (%s): owner calls = %d, want %d", i, step.Name, adm.count(), ownerCalls)
						}
						hbAssertOwnerAsk(t, adm.last(), step.Expect.OwnerAsk)
						var wantEnd string
						if step.Expect.Accepted {
							if isReplay {
								wantEnd = "answered.replay"
							} else {
								wantEnd = "answered.accepted"
							}
						} else {
							wantEnd = "answered.owner_" + step.Expect.Reason
						}
						if ev.end != wantEnd {
							t.Fatalf("step %d (%s): end = %q, want %q", i, step.Name, ev.end, wantEnd)
						}
					} else {
						if adm.count() != ownerCalls {
							t.Fatalf("step %d (%s): pre-owner refusal called owner", i, step.Name)
						}
						// A pre-owner open-row refusal on a cached row passes to Python and drops the cache entry.
						upstreamCalls++
						if h.upstreamCount() != upstreamCalls {
							t.Fatalf("step %d (%s): cached open-row refusal upstream=%d, want %d", i, step.Name, h.upstreamCount(), upstreamCalls)
						}
						if ev.end != "passed.cached_refusal" {
							t.Fatalf("step %d (%s): end = %q, want passed.cached_refusal", i, step.Name, ev.end)
						}
						if h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("step %d (%s): cache len = %d after cached refusal, want 0", i, step.Name, h.edge.heartbeats.cache.len())
						}
					}
				}
				if reads := h.rows.readCount(row.AuthorizationID); reads != 1 {
					t.Fatalf("stream %s read Spanner %d times, want 1 (row cache hit on seq >= 2)", sc.Name, reads)
				}
			})
		})
	}
	if !sawAboveHalfMS {
		t.Fatal("expected at least one accepted stream step with a fractional deadline above the half millisecond")
	}
	if !sawReplayDistinctDeadline {
		t.Fatal("expected at least one replay stream step with a candidate deadline distinct from its original")
	}
}

type hbWaiter struct {
	hold  chan struct{}
	acked chan struct{}
}

func (w hbWaiter) Wait(ctx context.Context) (string, error) {
	if w.hold != nil {
		select {
		case <-w.hold:
		case <-ctx.Done():
			return "", ctx.Err()
		}
		if w.acked != nil {
			close(w.acked)
		}
	}
	return "rec-id", nil
}

type hbOwnerLog struct {
	mu            sync.Mutex
	records       map[string][]record.Record
	holdSeq       int64
	heldPublished chan struct{}
	releaseHeld   chan struct{}
	heldAcked     chan struct{}
}

func (l *hbOwnerLog) Publish(lease string, data []byte) owner.Waiter {
	r, err := record.Decode(data)
	if err != nil {
		panic(err)
	}
	l.mu.Lock()
	if l.records == nil {
		l.records = map[string][]record.Record{}
	}
	l.records[lease] = append(l.records[lease], r)
	holdThis := l.holdSeq > 0 && r.Kind == record.Heartbeat && r.Snapshot != nil && r.Snapshot.GatewaySeq == l.holdSeq
	var pubCh, relCh, ackCh chan struct{}
	if holdThis {
		l.holdSeq = 0
		pubCh, relCh, ackCh = l.heldPublished, l.releaseHeld, l.heldAcked
	}
	l.mu.Unlock()
	if pubCh != nil {
		close(pubCh)
	}
	if relCh != nil {
		return hbWaiter{hold: relCh, acked: ackCh}
	}
	return hbWaiter{}
}

func (l *hbOwnerLog) Resume(string) {}

func (l *hbOwnerLog) recordsForAuth(lease, authID string) []record.Record {
	l.mu.Lock()
	defer l.mu.Unlock()
	var out []record.Record
	for _, r := range l.records[lease] {
		if r.Auth == authID {
			out = append(out, r)
		}
	}
	return out
}

type hbEmptyDrainSpanner struct {
	owner.Spanner
	clock func() time.Time
}

func (s hbEmptyDrainSpanner) ReadHoldDrainRows(context.Context, store.LeaseRef, string) ([]store.DrainRow, time.Time, error) {
	return nil, s.clock(), nil
}

type hbImmediateRecordLog struct{}

func (hbImmediateRecordLog) Publish(string, string, []byte) owner.Waiter { return hbWaiter{} }

type hbNoopFDStore struct{}

func (hbNoopFDStore) Append(context.Context, store.DrainTerminal) (store.AppendResult, error) {
	return store.AppendResult{}, errors.New("unused")
}

func (hbNoopFDStore) Disposition(context.Context, string) (store.Disposition, error) {
	return store.Disposition{}, errors.New("unused")
}

func (hbNoopFDStore) WrittenDisposition(context.Context, string) (store.Disposition, error) {
	return store.Disposition{}, errors.New("unused")
}

func (hbNoopFDStore) Revoke(context.Context, store.LeaseRef) (bool, time.Time, error) {
	return false, time.Time{}, errors.New("unused")
}

type hbNoopFDRecords struct{}

func (hbNoopFDRecords) Publish(string, string, string, []byte) frontdoor.Waiter { return nil }

type hbStaticMembers struct{ view ring.View }

func (m hbStaticMembers) View() (ring.View, time.Time) { return m.view, time.Time{} }

// TestHeartbeatAnsweringLateOwnerAndPassThroughs verifies how step 14 handles
// a real independently completing owner with Python replay against the same
// state, caller cancellation, every inconsistent or non-answered owner outcome,
// and pre-ask pass-throughs, forgetting cached rows and forwarding the exact
// signed body to Python without comparing.
func TestHeartbeatAnsweringLateOwnerAndPassThroughs(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))

	t.Run("real_frontdoor_late_owner_completes_and_python_replays_once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			parsedBase, st := edgeheartbeat.ParseRowForAnswer(baseRow)
			if st != edgeheartbeat.RowOK {
				t.Fatalf("ParseRowForAnswer status = %d", st)
			}
			// Seq 2 advances output tokens from 25 (running 150) to 30 (running 160).
			seq2HigherBody := hbRewriteRequestField(t, seq2Body, "usage", pyjson.Object{
				{Key: "input_tokens", Value: int64(100)},
				{Key: "output_tokens", Value: int64(30)},
			})

			holder := &LateAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{parsedBase.WorkspaceID},
				holder:           holder,
			})

			seq2Published := make(chan struct{})
			releaseSeq2 := make(chan struct{})
			seq2Acked := make(chan struct{})
			ownerLog := &hbOwnerLog{
				holdSeq:       2,
				heldPublished: seq2Published,
				releaseHeld:   releaseSeq2,
				heldAcked:     seq2Acked,
			}
			o, err := owner.New(owner.Config{
				Epoch:               1,
				Skew:                2 * time.Second,
				AnswerWait:          2 * time.Second,
				HoldLife:            time.Hour,
				HeartbeatEvery:      30 * time.Second,
				Grace:               time.Minute,
				RecordFullHeartbeat: true,
				NewAuthorization:    func(string) (string, error) { return parsedBase.AuthorizationID, nil },
				Clock:               h.clock,
				Enabled:             func(string) bool { return true },
				Spanner:             hbEmptyDrainSpanner{clock: h.clock},
				Node:                "owner-1:9000",
				RenewEvery:          time.Hour,
				Window:              3 * time.Hour,
				Records:             hbImmediateRecordLog{},
			}, ownerLog)
			if err != nil {
				t.Fatal(err)
			}
			defer o.Stop()

			lease, err := o.Take(parsedBase.LeaseID, parsedBase.WorkspaceID, 10_000, h.clock().Add(3*time.Hour))
			if err != nil {
				t.Fatal(err)
			}
			admitted, err := lease.Admit(owner.Admission{
				Estimate: parsedBase.EstimatedMicrodollars,
				Stream:   true,
				Boot:     []byte(parsedBase.StageDBootKid),
			})
			if err != nil {
				t.Fatal(err)
			}

			key := bytes.Repeat([]byte{0x7a}, frontdoor.MinKeySize)
			sealed, err := frontdoor.Seal(key, frontdoor.Envelope{
				Auth:      admitted.Auth,
				Workspace: parsedBase.WorkspaceID,
				Lease:     admitted.Lease,
				Owner:     "owner-1:9000",
				Estimate:  parsedBase.EstimatedMicrodollars,
				Stream:    true,
				EndOfLife: admitted.EndOfLife,
				Admission: parsedBase.Admission,
			})
			if err != nil {
				t.Fatal(err)
			}
			row := hbRowCopy(t, baseRow, func(_ *store.SettleRow, obj *pyjson.Object) {
				hbSetObjectField(obj, "fastpath_envelope", sealed)
				hbSetObjectField(obj, "fastpath_end_of_life", gwauth.EndOfLifeText(admitted.EndOfLife))
			})
			h.rows.by[row.AuthorizationID] = row

			local, err := frontdoor.NewLocal(o, "owner-1:9000", "us-central1", key)
			if err != nil {
				t.Fatal(err)
			}
			door, err := frontdoor.New(frontdoor.Config{
				Enabled:      func(string) bool { return true },
				Owners:       frontdoor.Direct{"owner-1:9000": local},
				Store:        hbNoopFDStore{},
				Records:      hbNoopFDRecords{},
				Members:      hbStaticMembers{},
				Key:          key,
				Shards:       func(string) int64 { return 1 },
				OwnerWait:    500 * time.Millisecond,
				PublishWait:  250 * time.Millisecond,
				AnswerWithin: 1200 * time.Millisecond,
				AppendWithin: 150 * time.Millisecond,
			})
			if err != nil {
				t.Fatal(err)
			}
			holder.Bind(door)

			var pyReplayed atomic.Bool
			var pyExpiresAtMS atomic.Int64
			h.setUpstream(func(w http.ResponseWriter, r *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(seq2HigherBody)) {
					t.Errorf("forwarded body mismatch:\ngot:  %q\nwant: %q", body, seq2HigherBody)
				}
				// Release the owner's in-flight publish AFTER the edge has passed
				// seq 2 on so the owner completes seq 2 on its own flusher.
				close(releaseSeq2)
				<-seq2Acked

				pyReq, err := edgeheartbeat.ParseRequest(body)
				if err != nil {
					t.Errorf("python ParseRequest: %v", err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				pyRow, st := edgeheartbeat.ParseRowForAnswer(h.rows.by[row.AuthorizationID])
				if st != edgeheartbeat.RowOK {
					t.Errorf("python ParseRowForAnswer: %v", st)
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				pyVerdict, pass := edgeheartbeat.EvaluatePreOwner(pyReq, pyRow, true,
					edgeheartbeat.BootCheck{State: edgeheartbeat.BootVerified, Kid: h.bootKid},
					edgeheartbeat.Env{HeartbeatEnabled: true, TypedRecords: true})
				if pass != edgeheartbeat.PassNone || !pyVerdict.Accepted {
					t.Errorf("python EvaluatePreOwner: %+v pass=%q", pyVerdict, pass)
					w.WriteHeader(http.StatusConflict)
					return
				}
				pyAsk, err := edgeheartbeat.OwnerHeartbeat(pyReq, pyRow, pyVerdict)
				if err != nil {
					t.Errorf("python OwnerHeartbeat: %v", err)
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				pyAns := door.Heartbeat(r.Context(), pyAsk)
				if pyAns.Status != frontdoor.Accepted || pyAns.Hold == nil || pyAns.Hold.Before != 2 {
					t.Errorf("python replay answer = %+v (hold=%+v), want Accepted with Before=2", pyAns, pyAns.Hold)
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				pyReplayed.Store(true)
				pyExpiresAtMS.Store(pyAns.Deadline.UnixMilli())
				rep, err := edgeheartbeat.AcceptReply(pyVerdict.Seq, pyAns.Deadline.UnixMilli(), pyVerdict.CapMicro, pyVerdict.RunningMicro)
				if err != nil {
					t.Errorf("python AcceptReply: %v", err)
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				rep.WriteHeaders(w.Header(), heartbeatRequestID(r.Header))
				w.Header().Set("X-Upstream-Marker", "py-late-owner")
				w.WriteHeader(rep.Status)
				_, _ = w.Write(rep.Body)
			})

			// Seq 1 succeeds via the real FrontDoor and real Owner and populates the cache.
			rec1 := h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v, want answered.accepted", ev)
			}
			if rec1.Code != http.StatusOK || h.upstreamCount() != 0 || h.rows.readCount(row.AuthorizationID) != 1 {
				t.Fatalf("seq 1: code=%d upstream=%d reads=%d", rec1.Code, h.upstreamCount(), h.rows.readCount(row.AuthorizationID))
			}

			// Seq 2 hits the row cache; the owner hands seq 2 over to the log,
			// OwnerWait expires, and the edge drops the cache and forwards to Python.
			done2 := make(chan *httptest.ResponseRecorder, 1)
			go func() {
				done2 <- h.sendSigned(seq2HigherBody)
			}()
			<-seq2Published
			time.Sleep(500 * time.Millisecond)
			synctest.Wait()

			rec2 := <-done2
			ev2 := h.waitEnd()
			if ev2.end != "asked.retry" {
				t.Fatalf("seq 2 end = %+v, want asked.retry", ev2)
			}
			if !pyReplayed.Load() {
				t.Fatal("Python replay did not run against the shared owner")
			}
			wantBody := fmt.Sprintf(`{"accepted":true,"seq":2,"expires_at_ms":%d,"cap_micro":200,"running_micro":160}`, pyExpiresAtMS.Load())
			if rec2.Code != http.StatusOK || rec2.Body.String() != wantBody ||
				rec2.Header().Get("X-Upstream-Marker") != "py-late-owner" {
				t.Fatalf("seq 2 did not pass Python replay answer: code=%d hdr=%v body=%s", rec2.Code, rec2.Header(), rec2.Body.String())
			}
			if h.upstreamCount() != 1 {
				t.Fatalf("upstream calls = %d, want 1", h.upstreamCount())
			}
			if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Verified) {
				t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Verified)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cache len = %d after late owner, want 0", h.edge.heartbeats.cache.len())
			}

			// Reap the hold on the same owner after its deadline and grace pass,
			// and verify exactly one seq-2 snapshot and one charge of 160.
			h.advance(2 * time.Minute)
			if err := o.Reap(context.Background()); err != nil {
				t.Fatalf("owner Reap: %v", err)
			}
			synctest.Wait()

			recs := ownerLog.recordsForAuth(admitted.Lease, admitted.Auth)
			var seq1Count, seq2Count, reapCount int
			var reapCharge int64
			for _, r := range recs {
				switch r.Kind {
				case record.Heartbeat:
					if r.Snapshot != nil && r.Snapshot.GatewaySeq == 1 {
						seq1Count++
					} else if r.Snapshot != nil && r.Snapshot.GatewaySeq == 2 {
						seq2Count++
						if r.Snapshot.Running != 160 {
							t.Fatalf("seq 2 snapshot running = %d, want 160", r.Snapshot.Running)
						}
					}
				case record.Reap:
					reapCount++
					reapCharge = r.Charge
				}
			}
			if seq1Count != 1 || seq2Count != 1 || reapCount != 1 || reapCharge != 160 {
				t.Fatalf("owner log counts seq1=%d seq2=%d reap=%d charge=%d, want 1, 1, 1, 160",
					seq1Count, seq2Count, reapCount, reapCharge)
			}
			out, decided := lease.Decided(context.Background(), admitted.Auth)
			if !decided || out.Kind != record.Reap || out.Charge != 160 || out.SnapshotSeq == nil || *out.SnapshotSeq != 2 {
				t.Fatalf("lease.Decided = (%+v, %v), want Reap charge=160 snapshot_seq=2", out, decided)
			}
			books := lease.Books()
			if books.Consumed != 160 || books.Held != 0 || books.Open != 0 {
				t.Fatalf("lease.Books = %+v, want Consumed=160 Held=0 Open=0", books)
			}
		})
	})

	t.Run("caller_cancel_stops_owner_call_and_forgets_cache", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			entered := make(chan struct{})
			canceled := make(chan error, 1)
			var blockSeq2 atomic.Bool
			adm := &hbFakeAdmitter{
				fn: func(ctx context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 2 && blockSeq2.Load() {
						close(entered)
						<-ctx.Done()
						canceled <- ctx.Err()
						return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
					}
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow

			// Seed cache with seq 1.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v", ev)
			}

			blockSeq2.Store(true)
			ctx, cancel := context.WithCancel(context.Background())
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(seq2Body)).WithContext(ctx)
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(seq2Body)))
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(httptest.NewRecorder(), req)
			}()
			<-entered
			cancel()
			if err := <-canceled; !errors.Is(err, context.Canceled) {
				t.Fatalf("owner ctx err = %v, want context.Canceled", err)
			}
			<-done
			if ev := h.waitEnd(); ev.end != "asked.retry" {
				t.Fatalf("canceled end = %+v, want asked.retry", ev)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cache len = %d after cancel, want 0", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("accepted_answer_write_failure_counts_unwritten_not_answered", func(t *testing.T) {
		for _, tc := range []struct {
			name      string
			writeErr  error
			shortByte bool
		}{
			{"write_error", errors.New("broken pipe"), false},
			{"short_write", nil, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: []string{baseRow.WorkspaceID},
						admitter:         adm,
					})
					h.rows.by[baseRow.AuthorizationID] = baseRow

					// Seed cache with seq 1 on a normal writer.
					rec1 := h.sendSigned(vec.RequestBody)
					if ev := h.waitEnd(); ev.end != "answered.accepted" || rec1.Code != http.StatusOK {
						t.Fatalf("seq 1: ev=%+v code=%d", ev, rec1.Code)
					}
					if h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("cache len = %d after seq 1, want 1", h.edge.heartbeats.cache.len())
					}

					// Seq 2 gets an accepted owner reply whose caller write fails.
					req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(seq2Body))
					req.Header.Set(TokenHeader, hbTestToken)
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(seq2Body)))
					fw := &hbFailingWriter{err: tc.writeErr, shortByte: tc.shortByte}
					h.edge.ServeHTTP(fw, req)
					ev2 := h.waitEnd()
					if ev2.end != "unwritten" {
						t.Fatalf("seq 2 end = %+v, want unwritten", ev2)
					}
					if adm.count() != 2 || h.upstreamCount() != 0 || h.edge.heartbeats.cache.len() != 0 {
						t.Fatalf("seq 2: owner=%d upstream=%d cache=%d, want 2, 0, 0",
							adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
					}

					h.edge.WaitHeartbeats(context.Background())
					lines := parsedLines(t, h.logs)
					if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
						t.Fatalf("parsed count lines = %+v, want 1 heartbeats line", lines)
					}
					if lines[0].Counts["arrived"] != 2 || lines[0].Counts["answered"] != 1 {
						t.Fatalf("counts = %v, want arrived=2 answered=1", lines[0].Counts)
					}
					wantEnds := map[string]int64{"answered": 1, "unwritten": 1}
					if !maps.Equal(lines[0].ByName["ends"], wantEnds) {
						t.Fatalf("ends = %v, want %v", lines[0].ByName["ends"], wantEnds)
					}
					h.logs.mu.Lock()
					gotLogLines := append([]string(nil), h.logs.lines...)
					h.logs.mu.Unlock()
					var totalLine string
					for _, l := range gotLogLines {
						if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
							totalLine = l
						}
					}
					if !strings.Contains(totalLine, `totals={"answered.accepted":1,"arrived":2,"unwritten":1}`) {
						t.Fatalf("unexpected totals line: %q", totalLine)
					}
				})
			})
		}
	})

	t.Run("accepted_answer_after_caller_disconnect_over_pipe_counts_unwritten", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			entered := make(chan struct{})
			ownerDone := make(chan struct{})
			adm := &hbFakeAdmitter{
				fn: func(ctx context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if hb.GatewaySeq == 2 {
						close(entered)
						// Wait for the caller's disconnect to cancel ctx, then
						// return Accepted concurrently as peers.go can.
						<-ctx.Done()
						close(ownerDone)
						return hbAcceptedAnswer(deadline, hb)
					}
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow

			// Seed cache with seq 1.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v", ev)
			}

			srv, pl := newPipeServer(18082, false, nil, h.edge)
			defer srv.Close()

			conn, err := pl.dial(context.Background(), "tcp", srv.Listener.Addr().String())
			if err != nil {
				t.Fatalf("dial: %v", err)
			}
			bootSig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(seq2Body))
			rawReq := fmt.Sprintf(
				"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Type: application/json\r\n%s: %s\r\nContent-Length: %d\r\n\r\n%s",
				heartbeatPath, TokenHeader, hbTestToken, BootHeader, bootSig, len(seq2Body), seq2Body,
			)
			if _, err := io.WriteString(conn, rawReq); err != nil {
				t.Fatalf("write request: %v", err)
			}
			<-entered
			_ = conn.Close()
			<-ownerDone

			ev2 := h.waitEnd()
			if ev2.end != "unwritten" {
				t.Fatalf("disconnected accepted answer end = %+v, want unwritten", ev2)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cache len = %d after unwritten answer, want 0", h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("non_answered_and_inconsistent_owner_outcomes_pass_and_forget_cache", func(t *testing.T) {
		goodCounts := &record.Counts{InputTokens: 100, OutputTokens: 25}
		wrongCounts := &record.Counts{InputTokens: 100, OutputTokens: 24}
		goodEndpoint := "openai/gpt-made-up@openai/prepaid"
		for _, tc := range []struct {
			name    string
			sendSeq int64
			ans     frontdoor.HeartbeatAnswer
			doPanic bool
			wantEnd string
		}{
			{"retry", 2, frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}, false, "asked.retry"},
			{"decided", 2, frontdoor.HeartbeatAnswer{Status: frontdoor.Decided}, false, "asked.decided"},
			{"deadline_passed", 2, frontdoor.HeartbeatAnswer{Status: frontdoor.DeadlinePassed}, false, "asked.deadline_passed"},
			{"invalid", 2, frontdoor.HeartbeatAnswer{Status: frontdoor.Invalid}, false, "asked.invalid"},
			{"invalid_with_hold", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Invalid,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
			}, false, "asked.invalid"},
			{"rejected_no_hold", 2, frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected}, false, "asked.rejected"},
			{"rejected_unknown_rule", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: "unknown_rule"},
			}, false, "asked.rejected"},
			{"rejected_usage_regression_negative_before", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: -1, Rule: ownerRuleUsageRegression},
			}, false, "asked.rejected"},
			{"rejected_usage_regression_zero_before", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 0, Rule: ownerRuleUsageRegression},
			}, false, "asked.rejected"},
			{"rejected_usage_regression_before_not_less_than_seq", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 2, Rule: ownerRuleUsageRegression},
			}, false, "asked.rejected"},
			{"rejected_usage_regression_with_counts", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleUsageRegression, Counts: goodCounts},
			}, false, "asked.rejected"},
			{"rejected_endpoint_mismatch_negative_before", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: -1, Rule: ownerRuleEndpointMismatch},
			}, false, "asked.rejected"},
			{"rejected_endpoint_mismatch_on_seq_1", 1, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 0, Rule: ownerRuleEndpointMismatch},
			}, false, "asked.rejected"},
			{"rejected_endpoint_mismatch_before_not_less_than_seq", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 2, Rule: ownerRuleEndpointMismatch},
			}, false, "asked.rejected"},
			{"rejected_endpoint_mismatch_with_endpoint", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleEndpointMismatch, Endpoint: goodEndpoint},
			}, false, "asked.rejected"},
			{"rejected_with_stale_seq_rule", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
			}, false, "asked.rejected"},
			{"accepted_zero_deadline", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Accepted,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Counts: goodCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_no_hold", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
			}, false, "asked.accepted"},
			{"accepted_with_rule", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleUsageRegression, Counts: goodCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_before_zero_on_seq_2", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 0, Counts: goodCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_before_negative_on_seq_1", 1, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: -1, Counts: goodCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_before_above_seq", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 3, Counts: goodCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_missing_counts", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 1, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_mismatched_counts", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 1, Counts: wrongCounts, Endpoint: goodEndpoint},
			}, false, "asked.accepted"},
			{"accepted_mismatched_endpoint", 2, frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: 1, Counts: goodCounts, Endpoint: "other/model@openai/prepaid"},
			}, false, "asked.accepted"},
			{"stale_no_hold", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
			}, false, "asked.stale"},
			{"stale_empty_rule", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 2},
			}, false, "asked.stale"},
			{"stale_wrong_rule", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 2, Rule: ownerRuleUsageRegression},
			}, false, "asked.stale"},
			{"stale_before_less_than_seq", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
			}, false, "asked.stale"},
			{"stale_with_counts", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 2, Rule: ownerRuleStaleSeq, Counts: goodCounts},
			}, false, "asked.stale"},
			{"stale_with_endpoint", 2, frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 2, Rule: ownerRuleStaleSeq, Endpoint: goodEndpoint},
			}, false, "asked.stale"},
			{"owner_panic", 2, frontdoor.HeartbeatAnswer{}, true, "failed.panic"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					var triggered atomic.Bool
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							if !triggered.Load() {
								return hbAcceptedAnswer(deadline, hb)
							}
							if tc.doPanic {
								panic("owner exploded")
							}
							return tc.ans
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: []string{baseRow.WorkspaceID},
						admitter:         adm,
					})
					h.rows.by[baseRow.AuthorizationID] = baseRow
					wantBody := seq2Body
					if tc.sendSeq == 1 {
						wantBody = vec.RequestBody
					}
					// Return a deliberately different running_micro from Python to prove answering pass-through never compares.
					otherBody := pythonAcceptBody(tc.sendSeq, vec.Expect.CapMicro, "999999")
					wantDiff := tc.wantEnd == "asked.accepted" || tc.wantEnd == "asked.stale" || tc.wantEnd == "asked.rejected" || tc.wantEnd == "asked.invalid"
					const wantTrace = "abcdef0123456789abcdef0123456789"
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(wantBody)) {
							t.Errorf("forwarded body mismatch:\ngot:  %q\nwant: %q", body, wantBody)
						}
						// An inconsistent owner reply must already be logged
						// before the request is passed on to Python.
						beforePass := h.diffLines()
						if wantDiff && len(beforePass) != 1 {
							t.Errorf("diff lines before pass = %v, want 1", beforePass)
						}
						if !wantDiff && len(beforePass) != 0 {
							t.Errorf("unexpected diff lines before pass = %v", beforePass)
						}
						w.Header().Set("Content-Type", "application/json")
						w.Header().Set("X-Upstream-Marker", "py-passthrough")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(otherBody))
					})

					// Seq 1 seeds the cache.
					h.sendSigned(vec.RequestBody)
					if ev := h.waitEnd(); ev.end != "answered.accepted" {
						t.Fatalf("seq 1 end = %+v", ev)
					}
					if h.rows.readCount(baseRow.AuthorizationID) != 1 || h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seq 1 did not seed cache: reads=%d len=%d",
							h.rows.readCount(baseRow.AuthorizationID), h.edge.heartbeats.cache.len())
					}

					// Second request triggers the non-answered or inconsistent owner outcome.
					triggered.Store(true)
					rec := h.sendSigned(wantBody, map[string][]string{
						"X-Cloud-Trace-Context": {wantTrace + "/1;o=1"},
					})
					ev := h.waitEnd()
					if ev.end != tc.wantEnd {
						t.Fatalf("end = %q, want %q", ev.end, tc.wantEnd)
					}
					if rec.Code != http.StatusOK || rec.Body.String() != otherBody ||
						rec.Header().Get("X-Upstream-Marker") != "py-passthrough" {
						t.Fatalf("did not pass Python answer through: code=%d hdr=%v body=%s", rec.Code, rec.Header(), rec.Body.String())
					}
					if h.upstreamCount() != 1 {
						t.Fatalf("upstream count = %d, want 1", h.upstreamCount())
					}
					if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Verified) {
						t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Verified)
					}
					diffs := h.diffLines()
					if wantDiff {
						if len(diffs) != 1 {
							t.Fatalf("diff lines = %v, want exactly 1", diffs)
						}
						wantPrefix := fmt.Sprintf(
							"%sauthorization_id=%s seq=%d what=%s edge_status=200 edge_reason=accepted python_status=0 python_reason=owner.%s trace=%s ",
							hbDiffPref, baseRow.AuthorizationID, tc.sendSeq, hbDiffOwnerAnswer, cleanReasonToken(string(tc.ans.Status)), wantTrace,
						)
						if !strings.HasPrefix(diffs[0], wantPrefix) {
							t.Fatalf("diff line = %q, want prefix %q", diffs[0], wantPrefix)
						}
					} else if len(diffs) != 0 {
						t.Fatalf("unexpected diff lines on answering pass-through: %v", diffs)
					}
					if h.edge.heartbeats.cache.len() != 0 {
						t.Fatalf("cache len = %d after %s, want 0", h.edge.heartbeats.cache.len(), tc.name)
					}
				})
			})
		}
	})

	t.Run("inconsistent_first_owner_accept_logged_before_consistent_replay", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var ownerCalls atomic.Int32
			goodCounts := &record.Counts{InputTokens: 100, OutputTokens: 25}
			goodEndpoint := "openai/gpt-made-up@openai/prepaid"
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if ownerCalls.Add(1) == 1 {
						return hbAcceptedAnswer(deadline, hb)
					}
					// Seq 2 commits on the owner but reports an impossible Before=0.
					return frontdoor.HeartbeatAnswer{
						Status:   frontdoor.Accepted,
						Deadline: deadline,
						Hold:     &frontdoor.HeartbeatHold{Before: 0, Counts: goodCounts, Endpoint: goodEndpoint},
					}
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow

			pySeq2Body := pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
			var diffsSeenByUpstream []string
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(seq2Body)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
				}
				// Python replays seq 2 and sees a consistent replay, so it logs
				// nothing; the edge must have already recorded the bad reply.
				diffsSeenByUpstream = h.diffLines()
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pySeq2Body))
			})

			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v", ev)
			}
			rec := h.sendSigned(seq2Body)
			if ev := h.waitEnd(); ev.end != "asked.accepted" {
				t.Fatalf("seq 2 end = %+v, want asked.accepted", ev)
			}
			if rec.Code != http.StatusOK || rec.Body.String() != pySeq2Body {
				t.Fatalf("seq 2 response = %d %s, want 200 %s", rec.Code, rec.Body.String(), pySeq2Body)
			}
			if len(diffsSeenByUpstream) != 1 || !strings.Contains(diffsSeenByUpstream[0], "owner_before=0 owner_rule=-") {
				t.Fatalf("diffs before replay = %v, want 1 line with owner_before=0", diffsSeenByUpstream)
			}
			if got := h.diffLines(); len(got) != 1 {
				t.Fatalf("total diff lines = %v, want 1", got)
			}
		})
	})

	t.Run("invalid_owner_answer_logged_once_before_successful_python_replay", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var ownerCalls atomic.Int32
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if ownerCalls.Add(1) == 1 {
						return hbAcceptedAnswer(deadline, hb)
					}
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Invalid}
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow

			pySeq2Body := pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
			var diffsSeenByUpstream []string
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(seq2Body)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
				}
				diffsSeenByUpstream = h.diffLines()
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pySeq2Body))
			})

			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v", ev)
			}
			rec := h.sendSigned(seq2Body)
			if ev := h.waitEnd(); ev.end != "asked.invalid" {
				t.Fatalf("seq 2 end = %+v, want asked.invalid", ev)
			}
			if rec.Code != http.StatusOK || rec.Body.String() != pySeq2Body {
				t.Fatalf("seq 2 response = %d %s, want 200 %s", rec.Code, rec.Body.String(), pySeq2Body)
			}
			if len(diffsSeenByUpstream) != 1 ||
				!strings.Contains(diffsSeenByUpstream[0], "python_reason=owner.invalid") ||
				!strings.Contains(diffsSeenByUpstream[0], "owner_before=unsaid owner_rule=-") {
				t.Fatalf("diffs before replay = %v, want 1 invalid owner diff line", diffsSeenByUpstream)
			}
			if got := h.diffLines(); len(got) != 1 {
				t.Fatalf("total diff lines = %v, want 1", got)
			}
		})
	})

	t.Run("post_forward_cache_eviction_after_concurrent_reload", func(t *testing.T) {
		seq3Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(3))
		for _, tc := range []struct {
			name          string
			upstreamErr   error
			status        int
			refusalBy     string
			respBody      string
			wantCacheLeft int
		}{
			{
				name:          "already_terminal_forgets_reloaded_row",
				status:        http.StatusConflict,
				refusalBy:     "python",
				respBody:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
				wantCacheLeft: 0,
			},
			{
				name:          "unknown_authorization_forgets_reloaded_row",
				status:        http.StatusNotFound,
				refusalBy:     "python",
				respBody:      pythonRefusalBody(http.StatusNotFound, edgeheartbeat.ReasonUnknownAuthorization),
				wantCacheLeft: 0,
			},
			{
				name:          "owner_retry_forgets_reloaded_row",
				status:        http.StatusServiceUnavailable,
				refusalBy:     "owner",
				respBody:      pythonOwnerRetryBody(),
				wantCacheLeft: 0,
			},
			{
				name:          "server_error_forgets_reloaded_row",
				status:        http.StatusInternalServerError,
				respBody:      `{"error":{"code":500,"message":"boom","type":"internal_error","source":"router"}}`,
				wantCacheLeft: 0,
			},
			{
				name:          "unobserved_upstream_error_forgets_reloaded_row",
				upstreamErr:   errors.New("upstream down"),
				status:        http.StatusBadGateway,
				wantCacheLeft: 0,
			},
			{
				name:          "python_accept_keeps_reloaded_row",
				status:        http.StatusOK,
				respBody:      pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String()),
				wantCacheLeft: 1,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							if hb.GatewaySeq == 2 {
								return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
							}
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					var h *hbHarness
					reloadInCache := func() {
						if h.edge.heartbeats.cache.len() != 0 {
							t.Errorf("cache len before concurrent reload = %d, want 0", h.edge.heartbeats.cache.len())
						}
						// Simulate a concurrent heartbeat reloading the open row while Python
						// is handling the forwarded seq 2 request.
						rec3 := h.sendSigned(seq3Body)
						if ev3 := h.waitEnd(); ev3.end != "answered.accepted" || rec3.Code != http.StatusOK {
							t.Errorf("concurrent reload seq 3: ev=%+v code=%d", ev3, rec3.Code)
						}
						if h.edge.heartbeats.cache.len() != 1 {
							t.Errorf("cache len after concurrent reload = %d, want 1", h.edge.heartbeats.cache.len())
						}
					}
					opts := hbOpts{
						answerWorkspaces: []string{baseRow.WorkspaceID},
						admitter:         adm,
					}
					if tc.upstreamErr != nil {
						opts.transport = hbRoundTripFunc(func(_ *http.Request) (*http.Response, error) {
							reloadInCache()
							return nil, tc.upstreamErr
						})
					}
					h = newHeartbeatHarness(t, opts)
					h.rows.by[baseRow.AuthorizationID] = baseRow
					if tc.upstreamErr == nil {
						h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
							if !bytes.Equal(body, []byte(seq2Body)) {
								t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
							}
							reloadInCache()
							w.Header().Set("Content-Type", "application/json")
							if tc.refusalBy != "" {
								w.Header().Set(heartbeatRefusalByHeader, tc.refusalBy)
							}
							w.WriteHeader(tc.status)
							_, _ = w.Write([]byte(tc.respBody))
						})
					}

					// Seq 1 seeds the cache.
					h.sendSigned(vec.RequestBody)
					if ev1 := h.waitEnd(); ev1.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seq 1 seed: ev=%+v cache=%d", ev1, h.edge.heartbeats.cache.len())
					}

					// Seq 2 gets Retry from the owner, forgets the cache before forwarding,
					// and observes Python's forwarded outcome after seq 3 reloads the cache.
					rec2 := h.sendSigned(seq2Body)
					ev2 := h.waitEnd()
					if ev2.end != "asked.retry" || rec2.Code != tc.status {
						t.Fatalf("seq 2: ev=%+v code=%d, want asked.retry/%d", ev2, rec2.Code, tc.status)
					}
					if h.edge.heartbeats.cache.len() != tc.wantCacheLeft {
						t.Fatalf("cache len after forwarded %s = %d, want %d",
							tc.name, h.edge.heartbeats.cache.len(), tc.wantCacheLeft)
					}
				})
			})
		}
	})

	t.Run("pre_ask_pass_throughs_and_unbound_admitter", func(t *testing.T) {
		pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

		for _, tc := range []struct {
			name        string
			opts        func(*hbOpts)
			setup       func(*hbHarness)
			wantEnd     string
			wantVerdict Verdict
		}{
			{
				name:        "no_snapshot",
				opts:        func(o *hbOpts) { o.snapshotExpired = true },
				wantEnd:     "passed.no_snapshot",
				wantVerdict: Verified,
			},
			{
				name: "boot_unread",
				setup: func(h *hbHarness) {
					h.boots.err = errors.New("boot table down")
				},
				wantEnd:     "passed.boot_unread",
				wantVerdict: Unread,
			},
			{
				name: "not_marked",
				setup: func(h *hbHarness) {
					r := baseRow
					r.LeaseMark = spanner.NullString{StringVal: marks.Settles, Valid: true}
					r.Payload = spanner.NullString{StringVal: strings.Replace(r.Payload.StringVal, `"settle,hb"`, `"settle"`, 1), Valid: true}
					h.rows.by[r.AuthorizationID] = r
				},
				wantEnd:     "passed.not_marked",
				wantVerdict: Unchecked,
			},
			{
				name: "row_unreadable",
				setup: func(h *hbHarness) {
					r := baseRow
					r.Payload = spanner.NullString{StringVal: "{broken", Valid: true}
					h.rows.by[r.AuthorizationID] = r
				},
				wantEnd:     "passed.row_unreadable",
				wantVerdict: Unchecked,
			},
			{
				name: "row_unread",
				setup: func(h *hbHarness) {
					h.rows.err = errors.New("spanner down")
				},
				wantEnd:     "passed.row_unread",
				wantVerdict: Unchecked,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					opts := hbOpts{
						answerWorkspaces: []string{baseRow.WorkspaceID},
						admitter:         adm,
					}
					if tc.opts != nil {
						tc.opts(&opts)
					}
					h := newHeartbeatHarness(t, opts)
					h.rows.by[baseRow.AuthorizationID] = baseRow
					if tc.setup != nil {
						tc.setup(h)
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(vec.RequestBody)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(pyBody))
					})
					rec := h.sendSigned(vec.RequestBody)
					ev := h.waitEnd()
					if ev.end != tc.wantEnd {
						t.Fatalf("end = %q, want %q", ev.end, tc.wantEnd)
					}
					if rec.Code != http.StatusOK || rec.Body.String() != pyBody {
						t.Fatalf("response: code=%d body=%s", rec.Code, rec.Body.String())
					}
					if adm.count() != 0 || h.upstreamCount() != 1 {
						t.Fatalf("owner=%d upstream=%d, want 0 and 1", adm.count(), h.upstreamCount())
					}
					if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(tc.wantVerdict) {
						t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, tc.wantVerdict)
					}
				})
			})
		}

		t.Run("busy_passes_to_python", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				entered := make(chan struct{})
				release := make(chan struct{})
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						close(entered)
						<-release
						return hbAcceptedAnswer(deadline, hb)
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					admitter:         adm,
					atOnce:           1,
				})
				h.rows.by[baseRow.AuthorizationID] = baseRow
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if !bytes.Equal(body, []byte(vec.RequestBody)) {
						t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
					}
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyBody))
				})

				firstDone := make(chan *httptest.ResponseRecorder, 1)
				go func() {
					firstDone <- h.sendSigned(vec.RequestBody)
				}()
				<-entered

				// Second request finds AtOnce=1 full and passes to Python immediately.
				rec2 := h.sendSigned(vec.RequestBody)
				ev2 := h.waitEnd()
				if ev2.end != "failed.busy" || rec2.Code != http.StatusOK || h.upstreamCount() != 1 {
					t.Fatalf("busy request: ev=%+v code=%d upstream=%d", ev2, rec2.Code, h.upstreamCount())
				}

				close(release)
				rec1 := <-firstDone
				ev1 := h.waitEnd()
				if ev1.end != "answered.accepted" || rec1.Code != http.StatusOK || adm.count() != 1 {
					t.Fatalf("first request: ev=%+v code=%d owner=%d", ev1, rec1.Code, adm.count())
				}
			})
		})

		t.Run("policy_expired_in_transit_passes_and_forgets_cache", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return hbAcceptedAnswer(deadline, hb)
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					admitter:         adm,
				})
				h.rows.by[baseRow.AuthorizationID] = baseRow
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if !bytes.Equal(body, []byte(seq2Body)) {
						t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
					}
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyBody))
				})
				// Seed cache while policy is fresh.
				h.sendSigned(vec.RequestBody)
				if ev := h.waitEnd(); ev.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
					t.Fatalf("seed failed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
				}
				// Advance the clock while the body is in transit so the arrival
				// check passes but the post-body freshness check sees expiry.
				pr, pw := io.Pipe()
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
				req.Header.Set(TokenHeader, hbTestToken)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(seq2Body)))
				rec := httptest.NewRecorder()
				done := make(chan struct{})
				go func() {
					defer close(done)
					h.edge.ServeHTTP(rec, req)
				}()
				mid := len(seq2Body) / 2
				if _, err := pw.Write([]byte(seq2Body[:mid])); err != nil {
					t.Fatal(err)
				}
				h.advance(time.Duration(routingsnapshot.PolicyLifetimeSeconds+10) * time.Second)
				if _, err := pw.Write([]byte(seq2Body[mid:])); err != nil {
					t.Fatal(err)
				}
				if err := pw.Close(); err != nil {
					t.Fatal(err)
				}
				<-done
				if ev := h.waitEnd(); ev.end != "passed.no_rules" {
					t.Fatalf("expired in transit end = %+v, want passed.no_rules", ev)
				}
				if rec.Code != http.StatusOK || h.upstreamCount() != 1 || adm.count() != 1 || h.edge.heartbeats.cache.len() != 0 {
					t.Fatalf("expired in transit: code=%d upstream=%d owner=%d cache=%d",
						rec.Code, h.upstreamCount(), adm.count(), h.edge.heartbeats.cache.len())
				}
			})
		})

		t.Run("unparseable_body_in_answering_mode_passes_and_compares", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					admitter:         adm,
				})
				badBody := `{"authorization_id":123}`
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if !bytes.Equal(body, []byte(badBody)) {
						t.Errorf("forwarded body mismatch: got %q, want %q", body, badBody)
					}
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusUnprocessableEntity)
					_, _ = w.Write([]byte(`{"detail":"bad"}`))
				})
				rec := h.sendSigned(badBody)
				if ev := h.waitEnd(); ev.end != "passed.body" {
					t.Fatalf("unparseable body end = %+v, want passed.body", ev)
				}
				if rec.Code != http.StatusUnprocessableEntity || h.upstreamCount() != 1 || adm.count() != 0 {
					t.Fatalf("unparseable body: code=%d upstream=%d owner=%d", rec.Code, h.upstreamCount(), adm.count())
				}
			})
		})

		t.Run("unparseable_coerced_body_in_answering_mode_drops_cache_like_busy", func(t *testing.T) {
			coercedSeq2 := hbRewriteRequestField(t, vec.RequestBody, "seq", "2")
			for _, tc := range []struct {
				name          string
				upstreamErr   error
				status        int
				refusalBy     string
				respBody      string
				wantEnd       string
				wantCacheLeft int
			}{
				{
					name:          "already_terminal_drops_cache",
					status:        http.StatusConflict,
					refusalBy:     "python",
					respBody:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
					wantEnd:       "passed.body",
					wantCacheLeft: 0,
				},
				{
					name:          "owner_retry_drops_cache",
					status:        http.StatusServiceUnavailable,
					refusalBy:     "owner",
					respBody:      pythonOwnerRetryBody(),
					wantEnd:       "passed.body",
					wantCacheLeft: 0,
				},
				{
					name:          "upstream_unreachable_drops_cache",
					upstreamErr:   errors.New("upstream down"),
					status:        http.StatusBadGateway,
					wantEnd:       "passed.body",
					wantCacheLeft: 0,
				},
				{
					name:          "python_accept_keeps_cache_and_records_gap",
					status:        http.StatusOK,
					respBody:      pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String()),
					wantEnd:       "gap.body",
					wantCacheLeft: 1,
				},
			} {
				t.Run(tc.name, func(t *testing.T) {
					bubble.Test(t, func(t *testing.T) {
						adm := &hbFakeAdmitter{
							fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
								return hbAcceptedAnswer(deadline, hb)
							},
						}
						var opts hbOpts
						opts.answerWorkspaces = []string{baseRow.WorkspaceID}
						opts.admitter = adm
						if tc.upstreamErr != nil {
							opts.transport = hbRoundTripFunc(func(_ *http.Request) (*http.Response, error) {
								return nil, tc.upstreamErr
							})
						}
						h := newHeartbeatHarness(t, opts)
						h.rows.by[baseRow.AuthorizationID] = baseRow
						if tc.upstreamErr == nil {
							h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
								if !bytes.Equal(body, []byte(coercedSeq2)) {
									t.Errorf("forwarded body mismatch: got %q, want %q", body, coercedSeq2)
								}
								w.Header().Set("Content-Type", "application/json")
								if tc.refusalBy != "" {
									w.Header().Set(heartbeatRefusalByHeader, tc.refusalBy)
								}
								w.WriteHeader(tc.status)
								_, _ = w.Write([]byte(tc.respBody))
							})
						}

						// Seq 1 seeds the cache in answering mode.
						h.sendSigned(vec.RequestBody)
						if ev := h.waitEnd(); ev.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
							t.Fatalf("seed failed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
						}

						// Signed coerced "seq":"2" passes to Python; cache invalidation
						// must already have happened when ServeHTTP returns.
						rec := h.sendSigned(coercedSeq2)
						if h.edge.heartbeats.cache.len() != tc.wantCacheLeft {
							t.Fatalf("cache len right after ServeHTTP = %d, want %d",
								h.edge.heartbeats.cache.len(), tc.wantCacheLeft)
						}
						ev := h.waitEnd()
						if ev.end != tc.wantEnd || rec.Code != tc.status {
							t.Fatalf("coerced seq 2: ev=%+v code=%d, want %s/%d", ev, rec.Code, tc.wantEnd, tc.status)
						}
					})
				})
			}
		})

		t.Run("unbound_late_admitter_compares_then_answers_once_bound", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				holder := &LateAdmitter{}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					holder:           holder,
				})
				h.rows.by[baseRow.AuthorizationID] = baseRow
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if !bytes.Equal(body, []byte(vec.RequestBody)) {
						t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
					}
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("X-Upstream-Marker", "py-unbound")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyBody))
				})

				rec1 := h.sendSigned(vec.RequestBody, hbRequestHeaders(vec.RequestHeaders, nil))
				if ev := h.waitEnd(); ev.end != "same" {
					t.Fatalf("unbound end = %+v, want same", ev)
				}
				if rec1.Header().Get("X-Upstream-Marker") != "py-unbound" || h.upstreamCount() != 1 {
					t.Fatalf("unbound did not pass to Python: hdr=%v upstream=%d", rec1.Header(), h.upstreamCount())
				}

				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return hbAcceptedAnswer(deadline, hb)
					},
				}
				holder.Bind(adm)

				rec2 := h.sendSigned(vec.RequestBody, hbRequestHeaders(vec.RequestHeaders, nil))
				if ev := h.waitEnd(); ev.end != "answered.accepted" {
					t.Fatalf("bound end = %+v, want answered.accepted", ev)
				}
				if rec2.Header().Get("X-Upstream-Marker") != "" || h.upstreamCount() != 1 || adm.count() != 1 {
					t.Fatalf("bound did not answer: hdr=%v upstream=%d owner=%d", rec2.Header(), h.upstreamCount(), adm.count())
				}
				hbAssertAnsweredReply(t, rec2, vec.Expect, vf.OmittedResponseHeaders)
			})
		})
	})
}

// TestHeartbeatAnsweringSelectionPercentAndHeldBack verifies workspace
// selection via AnswerWorkspaces and AnswerPercent, unnamed workspaces passing
// unchanged and comparing as in step 13, and step 14's held-back hundredth.
func TestHeartbeatAnsweringSelectionPercentAndHeldBack(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	reqIDHdr := hbRequestHeaders(vec.RequestHeaders, nil)

	findAuthID := func(prefix string, wantHeld bool) string {
		for i := 0; ; i++ {
			id := fmt.Sprintf("%s-%d", prefix, i)
			if marks.HeldBack(id, marks.StepHeartbeatAnswers) == wantHeld {
				return id
			}
		}
	}

	makeRowAndBody := func(t *testing.T, authID, workspaceID string) (store.SettleRow, string) {
		t.Helper()
		row := hbRowCopy(t, baseRow, func(r *store.SettleRow, obj *pyjson.Object) {
			r.AuthorizationID = authID
			r.WorkspaceID = workspaceID
			hbSetObjectField(obj, "id", authID)
			hbSetObjectField(obj, "workspace_id", workspaceID)
		})
		body := hbRewriteRequestField(t, vec.RequestBody, "authorization_id", authID)
		return row, body
	}

	t.Run("named_workspace_answered_and_unnamed_workspace_passes_and_compares", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			namedAuth := findAuthID("gwa-named", false)
			unnamedAuth := findAuthID("gwa-unnamed", false)
			namedRow, namedBody := makeRowAndBody(t, namedAuth, "ws-named")
			unnamedRow, unnamedBody := makeRowAndBody(t, unnamedAuth, "ws-unnamed")

			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{"ws-named"},
				admitter:         adm,
			})
			h.rows.by[namedAuth] = namedRow
			h.rows.by[unnamedAuth] = unnamedRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(unnamedBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, unnamedBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-unnamed")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			// Unnamed workspace passes to Python unchanged and runs step-13 comparison.
			recUnnamed := h.sendSigned(unnamedBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same" || ev.authID != unnamedAuth {
				t.Fatalf("unnamed end = %+v, want same", ev)
			}
			if recUnnamed.Code != http.StatusOK || recUnnamed.Body.String() != pyBody ||
				recUnnamed.Header().Get("X-Upstream-Marker") != "py-unnamed" {
				t.Fatalf("unnamed response altered: code=%d hdr=%v body=%s", recUnnamed.Code, recUnnamed.Header(), recUnnamed.Body.String())
			}
			if h.upstreamCount() != 1 || adm.count() != 0 {
				t.Fatalf("unnamed: upstream=%d owner=%d, want 1 and 0", h.upstreamCount(), adm.count())
			}

			// Named workspace is answered directly by Go without touching Python.
			recNamed := h.sendSigned(namedBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "answered.accepted" || ev.authID != namedAuth {
				t.Fatalf("named end = %+v, want answered.accepted", ev)
			}
			if h.upstreamCount() != 1 || adm.count() != 1 {
				t.Fatalf("named: upstream=%d owner=%d, want 1 and 1", h.upstreamCount(), adm.count())
			}
			if recNamed.Header().Get("X-Upstream-Marker") != "" {
				t.Fatalf("named response carried upstream marker: %v", recNamed.Header())
			}
			hbAssertAnsweredReply(t, recNamed, vec.Expect, vf.OmittedResponseHeaders)
		})
	})

	t.Run("answer_percent_splits_workspaces_and_100_answers_all", func(t *testing.T) {
		var wsIn, wsOut string
		for i := 0; wsIn == "" || wsOut == ""; i++ {
			ws := fmt.Sprintf("ws-pct-step14-%d", i)
			if marks.Share(ws, marks.StepHeartbeatAnswers) < 50 {
				if wsIn == "" {
					wsIn = ws
				}
			} else if wsOut == "" {
				wsOut = ws
			}
		}
		inAuth := findAuthID("gwa-pct-in", false)
		outAuth := findAuthID("gwa-pct-out", false)
		inRow, inBody := makeRowAndBody(t, inAuth, wsIn)
		outRow, outBody := makeRowAndBody(t, outAuth, wsOut)

		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerPercent: 50,
				admitter:      adm,
			})
			h.rows.by[inAuth] = inRow
			h.rows.by[outAuth] = outRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(outBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, outBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-pct-out")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			recIn := h.sendSigned(inBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("in-share end = %+v, want answered.accepted", ev)
			}
			if h.upstreamCount() != 0 || adm.count() != 1 {
				t.Fatalf("in-share: upstream=%d owner=%d, want 0 and 1", h.upstreamCount(), adm.count())
			}
			hbAssertAnsweredReply(t, recIn, vec.Expect, vf.OmittedResponseHeaders)

			recOut := h.sendSigned(outBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("out-of-share end = %+v, want same", ev)
			}
			if recOut.Header().Get("X-Upstream-Marker") != "py-pct-out" || h.upstreamCount() != 1 || adm.count() != 1 {
				t.Fatalf("out-of-share: hdr=%v upstream=%d owner=%d", recOut.Header(), h.upstreamCount(), adm.count())
			}
		})

		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerPercent: 100,
				admitter:      adm,
			})
			h.rows.by[outAuth] = outRow

			recOut := h.sendSigned(outBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("100%% end = %+v, want answered.accepted", ev)
			}
			if h.upstreamCount() != 0 || adm.count() != 1 {
				t.Fatalf("100%%: upstream=%d owner=%d, want 0 and 1", h.upstreamCount(), adm.count())
			}
			hbAssertAnsweredReply(t, recOut, vec.Expect, vf.OmittedResponseHeaders)
		})
	})

	t.Run("held_back_hundredth_passes_compares_and_counts_in_held_back", func(t *testing.T) {
		heldAuth := findAuthID("gwa-hb-step14", true)
		normalAuth := findAuthID("gwa-hb-step14", false)
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-made-up")
		normalRow, normalBody := makeRowAndBody(t, normalAuth, "ws-made-up")

		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{"ws-made-up"},
				admitter:         adm,
			})
			h.rows.by[heldAuth] = heldRow
			h.rows.by[normalAuth] = normalRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(heldBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, heldBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream-Marker", "py-held-back")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			// Held-back authorization passes to Python, runs comparison, and never asks the owner.
			recHeld := h.sendSigned(heldBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same" || ev.authID != heldAuth {
				t.Fatalf("held-back end = %+v, want same", ev)
			}
			if recHeld.Header().Get("X-Upstream-Marker") != "py-held-back" || h.upstreamCount() != 1 || adm.count() != 0 {
				t.Fatalf("held-back: hdr=%v upstream=%d owner=%d", recHeld.Header(), h.upstreamCount(), adm.count())
			}

			// Normal authorization in the same workspace is answered by Go.
			recNormal := h.sendSigned(normalBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "answered.accepted" || ev.authID != normalAuth {
				t.Fatalf("normal end = %+v, want answered.accepted", ev)
			}
			if h.upstreamCount() != 1 || adm.count() != 1 {
				t.Fatalf("normal: upstream=%d owner=%d, want 1 and 1", h.upstreamCount(), adm.count())
			}
			hbAssertAnsweredReply(t, recNormal, vec.Expect, vf.OmittedResponseHeaders)

			h.edge.WaitHeartbeats(context.Background())
			h.logs.mu.Lock()
			gotLogLines := append([]string(nil), h.logs.lines...)
			h.logs.mu.Unlock()
			var totalLine string
			for _, l := range gotLogLines {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
					totalLine = l
				}
			}
			if totalLine == "" {
				t.Fatalf("missing last=1 totals line: %v", gotLogLines)
			}
			if !strings.Contains(totalLine, `totals={"answered.accepted":1,"arrived":2,"same":1}`) ||
				!strings.Contains(totalLine, `held_back={"same":1}`) {
				t.Fatalf("unexpected totals line: %q", totalLine)
			}
		})
	})

	t.Run("held_back_would_pass_counted_apart_from_held_back_same", func(t *testing.T) {
		heldAuth := findAuthID("gwa-hb-wouldpass", true)
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-made-up")
		heldSeq2OverCap := hbRewriteRequestField(t, hbRewriteRequestField(t, heldBody, "seq", int64(2)), "usage", pyjson.Object{
			{Key: "input_tokens", Value: int64(50)},
			{Key: "output_tokens", Value: int64(500)},
		})
		heldSeq2BadStarted := hbRewriteRequestField(t, hbRewriteRequestField(t, heldBody, "seq", int64(2)), "started_at_ms", int64(253402300800000))
		heldSeq2OK := hbRewriteRequestField(t, heldBody, "seq", int64(2))

		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{"ws-made-up"},
				admitter:         adm,
			})
			h.rows.by[heldAuth] = heldRow

			var respStatus int
			var respRefusalBy string
			var respBody string
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				if respRefusalBy != "" {
					w.Header().Set(heartbeatRefusalByHeader, respRefusalBy)
				}
				w.WriteHeader(respStatus)
				_, _ = w.Write([]byte(respBody))
			})

			// 1. Fresh seq 1 accept: answering edge would answer -> held_back.same = 1.
			respStatus, respRefusalBy, respBody = http.StatusOK, "", pyBody
			h.sendSigned(heldBody, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("1 fresh accept: got %+v, want same", ev)
			}
			if h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("cache len = %d after seq 1, want 1", h.edge.heartbeats.cache.len())
			}

			// 2. Cached seq 2 over cap: answering edge passes as passed.cached_refusal.
			// Must still compare, and count as same.would_pass instead of held_back.same.
			respStatus = http.StatusConflict
			respRefusalBy = "python"
			respBody = pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonUsageExceedsCap)
			h.sendSigned(heldSeq2OverCap, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same.would_pass" {
				t.Fatalf("2 cached over-cap refusal: got %+v, want same.would_pass", ev)
			}

			// 3. Cached seq 2 with bad_started_at: row-independent, answering edge
			// answers locally -> counts in held_back.same (now 2).
			respStatus = http.StatusBadRequest
			respRefusalBy = "python"
			respBody = pythonRefusalBody(http.StatusBadRequest, edgeheartbeat.ReasonBadStartedAt)
			h.sendSigned(heldSeq2BadStarted, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("3 cached row-independent refusal: got %+v, want same", ev)
			}

			// 4. Cached seq 2 with missing unregistered boot: answering edge passes
			// as passed.boot_missing -> counts as same.would_pass (now 2).
			respStatus = http.StatusUnauthorized
			respRefusalBy = "python"
			respBody = pythonRefusalBody(http.StatusUnauthorized, edgeheartbeat.ReasonBootNotAccepted)
			h.send(heartbeatPath, heldSeq2OK, map[string][]string{
				BootHeader: {hbSignBoot(h.otherPrv, "boot-unregistered", heartbeatPath, []byte(heldSeq2OK))},
			})
			if ev := h.waitEnd(); ev.end != "same.would_pass" {
				t.Fatalf("4 missing boot refusal: got %+v, want same.would_pass", ev)
			}

			// 5. Cached seq 2 accept when installed policy withdraws answering
			// during boot lookup: answering edge passes as passed.no_rules ->
			// counts as same.would_pass (now 3), not held_back.same.
			savedPol := h.edge.policy.current.Load()
			h.edge.mu.Lock()
			delete(h.edge.boots, h.bootKid)
			h.edge.mu.Unlock()
			h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
				maintPol, maintClaims, _ := buildSignedPolicy(
					t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{},
				)
				h.edge.policy.current.Store(&heldPolicy{policy: maintPol, claims: maintClaims})
				b, ok := h.boots.by[kid]
				return b, ok, nil
			}
			respStatus = http.StatusOK
			respRefusalBy = ""
			respBody = pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
			h.sendSigned(heldSeq2OK, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "same.would_pass" {
				t.Fatalf("5 policy withdrawn during boot: got %+v, want same.would_pass", ev)
			}
			h.boots.hook = nil
			h.edge.policy.current.Store(savedPol)

			// 6. Cached seq 2 over cap where Python unexpectedly accepts:
			// comparison must still catch and log the real difference.
			respStatus = http.StatusOK
			respRefusalBy = ""
			respBody = pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
			h.sendSigned(heldSeq2OverCap, reqIDHdr)
			if ev := h.waitEnd(); ev.end != "differs" || ev.diffClass != hbDiffRefuseVsAccept {
				t.Fatalf("6 cached over-cap diff: got %+v, want differs/%s", ev, hbDiffRefuseVsAccept)
			}
			if diffs := h.diffLines(); len(diffs) != 1 {
				t.Fatalf("diff lines = %v, want 1", diffs)
			}
			if adm.count() != 0 {
				t.Fatalf("held-back requests asked owner %d times, want 0", adm.count())
			}

			h.edge.WaitHeartbeats(context.Background())
			lines := parsedLines(t, h.logs)
			if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
				t.Fatalf("parsed count lines = %+v, want 1 heartbeats line", lines)
			}
			if lines[0].ByName["reasons"]["would_pass"] != 3 {
				t.Fatalf("reasons = %v, want would_pass=3", lines[0].ByName["reasons"])
			}

			h.logs.mu.Lock()
			gotLogLines := append([]string(nil), h.logs.lines...)
			h.logs.mu.Unlock()
			var totalLine string
			for _, l := range gotLogLines {
				if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
					totalLine = l
				}
			}
			if !strings.Contains(totalLine, `totals={"arrived":6,"differs":1,"same":2,"same.would_pass":3}`) ||
				!strings.Contains(totalLine, `held_back={"differs":1,"same":2,"same.would_pass":3}`) {
				t.Fatalf("unexpected totals line: %q", totalLine)
			}
		})
	})

	t.Run("held_back_would_pass_mirrors_switch_changes_and_local_refusals", func(t *testing.T) {
		heldAuth := findAuthID("gwa-hb-switchpass", true)
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-made-up")
		heldBadStarted := hbRewriteRequestField(t, heldBody, "started_at_ms", int64(253402300800000))
		ws := []string{"ws-made-up"}

		for _, tc := range []struct {
			name        string
			initHBOn    bool
			initTyped   bool
			body        string
			replaceHook func(h *hbHarness)
			respStatus  int
			respBy      string
			respBody    string
			wantEnd     string
		}{
			{
				name:      "accept_heartbeats_disabled_during_boot",
				initHBOn:  true,
				initTyped: true,
				body:      heldBody,
				replaceHook: func(h *hbHarness) {
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true,
							&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
				},
				respStatus: http.StatusOK,
				respBody:   pyBody,
				wantEnd:    "same.would_pass",
			},
			{
				name:      "accept_typed_records_disabled_during_boot",
				initHBOn:  true,
				initTyped: true,
				body:      heldBody,
				replaceHook: func(h *hbHarness) {
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, false,
							&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
				},
				respStatus: http.StatusOK,
				respBody:   pyBody,
				wantEnd:    "same.would_pass",
			},
			{
				name:      "local_refusal_maintenance_withdrawal_during_boot",
				initHBOn:  true,
				initTyped: true,
				body:      heldBadStarted,
				replaceHook: func(h *hbHarness) {
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true,
							&routingsnapshot.EdgeHeartbeats{})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
				},
				respStatus: http.StatusBadRequest,
				respBy:     "python",
				respBody:   pythonRefusalBody(http.StatusBadRequest, edgeheartbeat.ReasonBadStartedAt),
				wantEnd:    "same.would_pass",
			},
			{
				name:      "local_refusal_typed_records_flipped_during_boot",
				initHBOn:  true,
				initTyped: false,
				body:      heldBody,
				replaceHook: func(h *hbHarness) {
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true,
							&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
				},
				respStatus: http.StatusConflict,
				respBy:     "python",
				respBody:   pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonOutOfCohort),
				wantEnd:    "same.would_pass",
			},
			{
				name:      "disabled_503_maintenance_withdrawal_during_row_load",
				initHBOn:  false,
				initTyped: true,
				body:      heldBody,
				replaceHook: func(h *hbHarness) {
					h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true,
							&routingsnapshot.EdgeHeartbeats{})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						return heldRow, true, nil
					}
				},
				respStatus: http.StatusServiceUnavailable,
				respBody:   pythonRefusalBody(http.StatusServiceUnavailable, edgeheartbeat.ReasonHeartbeatsDisabled),
				wantEnd:    "same.would_pass",
			},
			{
				name:       "disabled_503_steady_counts_in_held_back_same",
				initHBOn:   false,
				initTyped:  true,
				body:       heldBody,
				respStatus: http.StatusServiceUnavailable,
				respBody:   pythonRefusalBody(http.StatusServiceUnavailable, edgeheartbeat.ReasonHeartbeatsDisabled),
				wantEnd:    "same",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					hbOn := tc.initHBOn
					typedOn := tc.initTyped
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
						heartbeatEnabled: &hbOn,
						typedRecords:     &typedOn,
					})
					h.rows.by[heldAuth] = heldRow
					if tc.replaceHook != nil {
						tc.replaceHook(h)
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
						w.Header().Set("Content-Type", "application/json")
						if tc.respBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, tc.respBy)
						}
						if tc.respStatus == http.StatusServiceUnavailable {
							w.Header().Set("Retry-After", "1")
						}
						w.WriteHeader(tc.respStatus)
						_, _ = w.Write([]byte(tc.respBody))
					})
					h.sendSigned(tc.body, reqIDHdr)
					ev := h.waitEnd()
					if ev.end != tc.wantEnd {
						t.Fatalf("%s: got %+v, want %s", tc.name, ev, tc.wantEnd)
					}
					if adm.count() != 0 {
						t.Fatalf("held-back request asked owner %d times", adm.count())
					}
				})
			})
		}
	})

	t.Run("held_back_clock_refreshed_after_pricing", func(t *testing.T) {
		heldAuth := findAuthID("gwa-hb-clockrefresh", true)
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-made-up")
		heldBadStarted := hbRewriteRequestField(t, heldBody, "started_at_ms", int64(253402300800000))
		ws := []string{"ws-made-up"}
		pastPolicy := time.Duration(routingsnapshot.PolicyLifetimeSeconds+10) * time.Second

		for _, tc := range []struct {
			name           string
			body           string
			refreshAtCheck bool
			respStatus     int
			respBy         string
			respBody       string
			wantEnd        string
			wantHeldJSON   string
		}{
			{
				name:         "accept_policy_expires_during_pricing",
				body:         heldBody,
				respStatus:   http.StatusOK,
				respBody:     pyBody,
				wantEnd:      "same.would_pass",
				wantHeldJSON: `held_back={"same.would_pass":1}`,
			},
			{
				name:         "local_refusal_policy_expires_during_pricing",
				body:         heldBadStarted,
				respStatus:   http.StatusBadRequest,
				respBy:       "python",
				respBody:     pythonRefusalBody(http.StatusBadRequest, edgeheartbeat.ReasonBadStartedAt),
				wantEnd:      "same.would_pass",
				wantHeldJSON: `held_back={"same.would_pass":1}`,
			},
			{
				name:           "accept_policy_refreshed_during_pricing_stays_same",
				body:           heldBody,
				refreshAtCheck: true,
				respStatus:     http.StatusOK,
				respBody:       pyBody,
				wantEnd:        "same",
				wantHeldJSON:   `held_back={"same":1}`,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
					})
					h.rows.by[heldAuth] = heldRow

					var afterBoot atomic.Bool
					var postBootReads atomic.Int32
					var refreshOnce sync.Once
					baseNow := h.clock()
					expiredAt := baseNow.Add(pastPolicy)
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						afterBoot.Store(true)
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
					h.edge.heartbeats.clock = func() time.Time {
						if !afterBoot.Load() {
							return baseNow
						}
						// First call after boot is the pre-pricing snapshot check;
						// the second is the held-back eligibility recheck.
						if postBootReads.Add(1) == 1 {
							return baseNow
						}
						if tc.refreshAtCheck {
							refreshOnce.Do(func() {
								h.advance(pastPolicy)
								p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, expiredAt.Unix()-5, true, true,
									&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
								h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
							})
						}
						return expiredAt
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
						w.Header().Set("Content-Type", "application/json")
						if tc.respBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, tc.respBy)
						}
						w.WriteHeader(tc.respStatus)
						_, _ = w.Write([]byte(tc.respBody))
					})

					h.sendSigned(tc.body, reqIDHdr)
					ev := h.waitEnd()
					h.waitInflight()
					if ev.end != tc.wantEnd {
						t.Fatalf("%s: got %+v, want %s", tc.name, ev, tc.wantEnd)
					}
					if adm.count() != 0 {
						t.Fatalf("held-back request asked owner %d times", adm.count())
					}
					h.edge.heartbeats.flush(false)
					h.logs.mu.Lock()
					gotLogLines := append([]string(nil), h.logs.lines...)
					h.logs.mu.Unlock()
					var totalLine string
					for _, l := range gotLogLines {
						if strings.HasPrefix(l, heartbeatsTotalPrefix) {
							totalLine = l
						}
					}
					if !strings.Contains(totalLine, tc.wantHeldJSON) {
						t.Fatalf("%s: totals line = %q, want %s", tc.name, totalLine, tc.wantHeldJSON)
					}
				})
			})
		}
	})
}

// TestHeartbeatAnsweringTallyAndLogs verifies that the heartbeat period line
// and cumulative totals line count answered heartbeats apart from compared and
// asked ones, distinguish every answered verdict, and report held_back counts.
func TestHeartbeatAnsweringTallyAndLogs(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	capVec := heartbeatVectorNamed(t, "refuse_charge_over_cap_without_prompt_overrun")
	baseRow := acceptVec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, acceptVec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, acceptVec.RequestBody, "seq", int64(2))
	pyBody := pythonAcceptBody(acceptVec.Expect.Seq, acceptVec.Expect.CapMicro, acceptVec.Expect.RunningMicro.String())

	findAuthID := func(prefix string, wantHeld bool) string {
		for i := 0; ; i++ {
			id := fmt.Sprintf("%s-%d", prefix, i)
			if marks.HeldBack(id, marks.StepHeartbeatAnswers) == wantHeld {
				return id
			}
		}
	}
	makeRowAndBody := func(t *testing.T, authID, workspaceID string) (store.SettleRow, string) {
		t.Helper()
		row := hbRowCopy(t, baseRow, func(r *store.SettleRow, obj *pyjson.Object) {
			r.AuthorizationID = authID
			r.WorkspaceID = workspaceID
			hbSetObjectField(obj, "id", authID)
			hbSetObjectField(obj, "workspace_id", workspaceID)
		})
		return row, hbRewriteRequestField(t, acceptVec.RequestBody, "authorization_id", authID)
	}

	bubble.Test(t, func(t *testing.T) {
		var nextFn func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer
		adm := &hbFakeAdmitter{
			fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
				return nextFn(hb)
			},
		}
		h := newHeartbeatHarness(t, hbOpts{
			answerWorkspaces: []string{"ws-made-up"},
			admitter:         adm,
		})
		h.rows.by[baseRow.AuthorizationID] = baseRow
		capAuth := findAuthID("gwa-tally-cap", false)
		capRow := hbRowCopy(t, capVec.Row.toSettleRow(t), func(r *store.SettleRow, obj *pyjson.Object) {
			r.AuthorizationID = capAuth
			hbSetObjectField(obj, "id", capAuth)
		})
		capBody := hbRewriteRequestField(t, capVec.RequestBody, "authorization_id", capAuth)
		h.rows.by[capAuth] = capRow

		unnamedAuth := findAuthID("gwa-tally-unnamed", false)
		unnamedRow, unnamedBody := makeRowAndBody(t, unnamedAuth, "ws-unnamed")
		h.rows.by[unnamedAuth] = unnamedRow

		heldAuth := findAuthID("gwa-tally-held", true)
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-made-up")
		h.rows.by[heldAuth] = heldRow

		var wantForwarded string
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
			if !bytes.Equal(body, []byte(wantForwarded)) {
				t.Errorf("forwarded body mismatch:\ngot:  %q\nwant: %q", body, wantForwarded)
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(pyBody))
		})

		// 1. answered.accepted
		nextFn = func(hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer { return hbAcceptedAnswer(deadline, hb) }
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "answered.accepted" {
			t.Fatalf("1: got %+v", ev)
		}
		// 2. answered.usage_exceeds_cap (pre-owner refusal on a freshly read open row)
		h.sendSigned(capBody)
		if ev := h.waitEnd(); ev.end != "answered.usage_exceeds_cap" {
			t.Fatalf("2: got %+v", ev)
		}
		// 3. answered.owner_stale_seq
		nextFn = func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{
				Status: frontdoor.Stale,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
			}
		}
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "answered.owner_stale_seq" {
			t.Fatalf("3: got %+v", ev)
		}
		// 4. answered.owner_endpoint_mismatch (requires seq > 1 and 0 <= before < seq)
		nextFn = func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleEndpointMismatch},
			}
		}
		h.sendSigned(seq2Body)
		if ev := h.waitEnd(); ev.end != "answered.owner_endpoint_mismatch" {
			t.Fatalf("4: got %+v", ev)
		}
		// 5. answered.owner_usage_regression (requires 1 <= before < seq)
		nextFn = func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{
				Status: frontdoor.Rejected,
				Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleUsageRegression},
			}
		}
		h.sendSigned(seq2Body)
		if ev := h.waitEnd(); ev.end != "answered.owner_usage_regression" {
			t.Fatalf("5: got %+v", ev)
		}
		// 6. answered.heartbeats_disabled
		savedPol := h.edge.policy.current.Load()
		ws := []string{"ws-made-up"}
		disPol, disClaims, _ := buildSignedPolicy(
			t, h.snapPrv, h.snapKid, h.clock().Unix()-5, false, true,
			&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws},
		)
		h.edge.policy.current.Store(&heldPolicy{policy: disPol, claims: disClaims})
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "answered.heartbeats_disabled" {
			t.Fatalf("6: got %+v", ev)
		}
		h.edge.policy.current.Store(savedPol)

		// 7. asked.retry
		wantForwarded = acceptVec.RequestBody
		nextFn = func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}
		}
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "asked.retry" {
			t.Fatalf("7: got %+v", ev)
		}
		// 8. asked.decided
		wantForwarded = acceptVec.RequestBody
		nextFn = func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{Status: frontdoor.Decided}
		}
		h.sendSigned(acceptVec.RequestBody)
		if ev := h.waitEnd(); ev.end != "asked.decided" {
			t.Fatalf("8: got %+v", ev)
		}
		// 9. same (unnamed workspace)
		wantForwarded = unnamedBody
		h.sendSigned(unnamedBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("9: got %+v", ev)
		}
		// 10. same (held-back hundredth)
		wantForwarded = heldBody
		h.sendSigned(heldBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("10: got %+v", ev)
		}

		h.edge.WaitHeartbeats(context.Background())

		lines := parsedLines(t, h.logs)
		if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
			t.Fatalf("parsed count lines = %+v, want 1 heartbeats line", lines)
		}
		got := lines[0]
		if got.Counts["arrived"] != 10 || got.Counts["answered"] != 6 {
			t.Fatalf("counts = %v, want arrived=10 answered=6", got.Counts)
		}
		wantEnds := map[string]int64{"answered": 6, "asked": 2, "same": 2}
		if !maps.Equal(got.ByName["ends"], wantEnds) {
			t.Fatalf("ends = %v, want %v", got.ByName["ends"], wantEnds)
		}
		wantReasons := map[string]int64{
			"accepted":                1,
			"decided":                 1,
			"heartbeats_disabled":     1,
			"owner_endpoint_mismatch": 1,
			"owner_stale_seq":         1,
			"owner_usage_regression":  1,
			"retry":                   1,
			"usage_exceeds_cap":       1,
		}
		if !maps.Equal(got.ByName["reasons"], wantReasons) {
			t.Fatalf("reasons = %v, want %v", got.ByName["reasons"], wantReasons)
		}

		h.logs.mu.Lock()
		gotLogLines := append([]string(nil), h.logs.lines...)
		h.logs.mu.Unlock()
		var totalLine string
		for _, l := range gotLogLines {
			if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
				totalLine = l
			}
		}
		if totalLine == "" {
			t.Fatalf("missing last=1 totals line: %v", gotLogLines)
		}
		fields := logFields(totalLine)
		wantTotals := map[string]int64{
			"answered.accepted":                1,
			"answered.heartbeats_disabled":     1,
			"answered.owner_endpoint_mismatch": 1,
			"answered.owner_stale_seq":         1,
			"answered.owner_usage_regression":  1,
			"answered.usage_exceeds_cap":       1,
			"arrived":                          10,
			"asked.decided":                    1,
			"asked.retry":                      1,
			"same":                             2,
		}
		var gotTotals map[string]int64
		if err := json.Unmarshal([]byte(fields["totals"]), &gotTotals); err != nil {
			t.Fatalf("parse totals %q: %v", fields["totals"], err)
		}
		if !maps.Equal(gotTotals, wantTotals) {
			t.Fatalf("totals = %v, want %v", gotTotals, wantTotals)
		}
		var gotHeld map[string]int64
		if err := json.Unmarshal([]byte(fields["held_back"]), &gotHeld); err != nil {
			t.Fatalf("parse held_back %q: %v", fields["held_back"], err)
		}
		if !maps.Equal(gotHeld, map[string]int64{"same": 1}) {
			t.Fatalf("held_back = %v, want map[same:1]", gotHeld)
		}
	})
}

// TestHeartbeatAnsweringSettledAndCachedRefusals verifies Must 2: settled rows
// always pass to Python, open-row refusals are answered only from a row read
// during the same request (never from a cached row), and a reap committed
// between heartbeats produces Python's already_terminal rather than a stale
// usage_exceeds_cap.
func TestHeartbeatAnsweringSettledAndCachedRefusals(t *testing.T) {
	acceptVec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
	openRow := acceptVec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, acceptVec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}

	t.Run("reap_between_heartbeats_forgets_cache_and_returns_python_already_terminal", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{openRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[openRow.AuthorizationID] = openRow

			// Seq 1 populates the open-row cache.
			rec1 := h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" {
				t.Fatalf("seq 1 end = %+v, want answered.accepted", ev)
			}
			if rec1.Code != http.StatusOK || h.edge.heartbeats.cache.len() != 1 || adm.count() != 1 {
				t.Fatalf("seq 1: code=%d cache=%d owner=%d", rec1.Code, h.edge.heartbeats.cache.len(), adm.count())
			}

			// The auditor commits a reap on Spanner, marking the row settled.
			settledForSameID := hbRowCopy(t, settledVec.Row.toSettleRow(t), func(r *store.SettleRow, obj *pyjson.Object) {
				r.AuthorizationID = openRow.AuthorizationID
				r.WorkspaceID = openRow.WorkspaceID
				r.ReservationID = openRow.ReservationID
				r.IdempotencyFingerprint = openRow.IdempotencyFingerprint
				r.InvocationNonce = openRow.InvocationNonce
				hbSetObjectField(obj, "id", openRow.AuthorizationID)
				hbSetObjectField(obj, "workspace_id", openRow.WorkspaceID)
				hbSetObjectField(obj, "credit_reservation_id", openRow.ReservationID.StringVal)
				hbSetObjectField(obj, "idempotency_fingerprint", openRow.IdempotencyFingerprint.StringVal)
				hbSetObjectField(obj, "invocation_nonce", openRow.InvocationNonce.StringVal)
				hbSetObjectField(obj, "finalized_generation_id", gwauth.GenerationID(openRow.AuthorizationID))
			})
			h.rows.mu.Lock()
			h.rows.by[openRow.AuthorizationID] = settledForSameID
			h.rows.mu.Unlock()

			// Seq 2 exceeds the cap. Go must NOT answer usage_exceeds_cap from the
			// cached open row; it passes to Python and drops the stale cache entry.
			seq2OverCap := hbRewriteRequestField(t, hbRewriteRequestField(t, acceptVec.RequestBody, "seq", int64(2)), "usage", pyjson.Object{
				{Key: "input_tokens", Value: int64(50)},
				{Key: "output_tokens", Value: int64(500)},
			})
			alreadyTerminalBody := pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)
			var wantBody string = seq2OverCap
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(wantBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, wantBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(alreadyTerminalBody))
			})

			rec2 := h.sendSigned(seq2OverCap)
			ev2 := h.waitEnd()
			if ev2.end != "passed.cached_refusal" {
				t.Fatalf("seq 2 end = %+v, want passed.cached_refusal", ev2)
			}
			if rec2.Code != http.StatusConflict || rec2.Body.String() != alreadyTerminalBody {
				t.Fatalf("seq 2 response = %d %s, want 409 already_terminal", rec2.Code, rec2.Body.String())
			}
			if h.upstreamCount() != 1 || adm.count() != 1 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("seq 2: upstream=%d owner=%d cache=%d, want 1, 1, 0",
					h.upstreamCount(), adm.count(), h.edge.heartbeats.cache.len())
			}

			// Seq 3 misses cache, reads the settled row from Spanner, and still passes to Python.
			seq3 := hbRewriteRequestField(t, acceptVec.RequestBody, "seq", int64(3))
			wantBody = seq3
			rec3 := h.sendSigned(seq3)
			ev3 := h.waitEnd()
			if ev3.end != "same" || rec3.Code != http.StatusConflict || rec3.Body.String() != alreadyTerminalBody {
				t.Fatalf("seq 3 settled: ev=%+v code=%d body=%s", ev3, rec3.Code, rec3.Body.String())
			}
			if h.upstreamCount() != 2 || adm.count() != 1 || h.rows.readCount(openRow.AuthorizationID) != 2 {
				t.Fatalf("seq 3 settled: upstream=%d owner=%d reads=%d, want 2, 1, 2",
					h.upstreamCount(), adm.count(), h.rows.readCount(openRow.AuthorizationID))
			}
		})
	})

	t.Run("cached_open_row_refusals_pass_while_row_independent_refusals_answer", func(t *testing.T) {
		for _, tc := range []struct {
			name         string
			body         string
			wantAnswered bool
			wantEnd      string
		}{
			{
				name:         "stream_false_passes_from_cache",
				body:         hbRewriteRequestField(t, acceptVec.RequestBody, "stream", false),
				wantAnswered: false,
				wantEnd:      "passed.cached_refusal",
			},
			{
				name:         "unknown_endpoint_passes_from_cache",
				body:         hbRewriteRequestField(t, acceptVec.RequestBody, "selected_endpoint_id", "missing/model@openai/prepaid"),
				wantAnswered: false,
				wantEnd:      "passed.cached_refusal",
			},
			{
				name:         "bad_started_at_answers_from_cache",
				body:         hbRewriteRequestField(t, acceptVec.RequestBody, "started_at_ms", int64(253402300800000)),
				wantAnswered: true,
				wantEnd:      "answered.bad_started_at",
			},
			{
				name: "bad_usage_answers_from_cache",
				body: hbRewriteRequestField(t, acceptVec.RequestBody, "usage", pyjson.Object{
					{Key: "input_tokens", Value: int64(0)},
					{Key: "output_tokens", Value: new(big.Int).Add(big.NewInt(1<<62), big.NewInt(1<<62))},
				}),
				wantAnswered: true,
				wantEnd:      "answered.bad_usage",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: []string{openRow.WorkspaceID},
						admitter:         adm,
					})
					h.rows.by[openRow.AuthorizationID] = openRow
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(tc.body)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, tc.body)
						}
						w.Header().Set("Content-Type", "application/json")
						w.Header().Set(heartbeatRefusalByHeader, "python")
						w.WriteHeader(http.StatusConflict)
						_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
					})

					// Seed cache with seq 1.
					h.sendSigned(acceptVec.RequestBody)
					if ev := h.waitEnd(); ev.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seed failed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
					}

					h.sendSigned(tc.body)
					ev := h.waitEnd()
					if ev.end != tc.wantEnd {
						t.Fatalf("end = %q, want %q", ev.end, tc.wantEnd)
					}
					if tc.wantAnswered {
						if h.upstreamCount() != 0 || h.edge.heartbeats.cache.len() != 1 {
							t.Fatalf("answered refusal: upstream=%d cache=%d, want 0 and 1",
								h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					} else {
						if h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("passed cached refusal: upstream=%d cache=%d, want 1 and 0",
								h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					}
				})
			})
		}
	})

	t.Run("settled_row_passes_even_when_heartbeats_disabled", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			hbDisabled := false
			adm := &hbFakeAdmitter{}
			settledRow := settledVec.Row.toSettleRow(t)
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{settledRow.WorkspaceID},
				admitter:         adm,
				heartbeatEnabled: &hbDisabled,
			})
			h.rows.by[settledRow.AuthorizationID] = settledRow
			disabledBody := pythonRefusalBody(http.StatusServiceUnavailable, edgeheartbeat.ReasonHeartbeatsDisabled)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(settledVec.RequestBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, settledVec.RequestBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(disabledBody))
			})
			rec := h.sendSigned(settledVec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "same" || rec.Code != http.StatusServiceUnavailable || h.upstreamCount() != 1 || adm.count() != 0 {
				t.Fatalf("settled disabled: ev=%+v code=%d upstream=%d owner=%d", ev, rec.Code, h.upstreamCount(), adm.count())
			}
		})
	})
}

// TestHeartbeatAnsweringBodyLimit verifies Must 3: the edge heartbeat body
// limit matches Python's 4 MiB default, answering a signed body at the limit
// and forwarding any larger body intact to Python for 413 without asking the
// owner.
func TestHeartbeatAnsweringBodyLimit(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	if maxHeartbeatBody != vf.MaxRequestBodyBytes {
		t.Fatalf("maxHeartbeatBody = %d, want Python Settings.max_request_body_bytes = %d",
			maxHeartbeatBody, vf.MaxRequestBodyBytes)
	}
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	padTo := func(size int) string {
		return vec.RequestBody + strings.Repeat(" ", size-len(vec.RequestBody))
	}

	t.Run("at_limit_answers_locally", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			atLimit := padTo(maxHeartbeatBody)
			rec := h.sendSigned(atLimit)
			ev := h.waitEnd()
			if ev.end != "answered.accepted" || rec.Code != http.StatusOK || adm.count() != 1 || h.upstreamCount() != 0 {
				t.Fatalf("at limit: ev=%+v code=%d owner=%d upstream=%d", ev, rec.Code, adm.count(), h.upstreamCount())
			}
		})
	})

	for _, chunked := range []bool{false, true} {
		name := "over_limit_declared_passes_for_413"
		if chunked {
			name = "over_limit_chunked_passes_for_413"
		}
		t.Run(name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return hbAcceptedAnswer(deadline, hb)
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{row.WorkspaceID},
					admitter:         adm,
				})
				h.rows.by[row.AuthorizationID] = row
				overLimit := padTo(maxHeartbeatBody + 1)
				if chunked {
					// Exceed maxHeartbeatBody by more than several 32 KiB reads
					// with distinct suffix bytes so truncating r.Body fails.
					const extraBytes = 128*1024 + 37
					suffix := make([]byte, extraBytes)
					for i := range suffix {
						suffix[i] = byte('a' + (i*31+i/251)%26)
					}
					overLimit = padTo(maxHeartbeatBody) + string(suffix)
				}
				var gotUpstream []byte
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					gotUpstream = append([]byte(nil), body...)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusRequestEntityTooLarge)
					_, _ = w.Write([]byte(`{"error":{"code":413,"message":"Request body is too large","type":"payload_too_large"}}`))
				})

				var bodyReader io.Reader = strings.NewReader(overLimit)
				if chunked {
					bodyReader = &hbChunkedReader{r: strings.NewReader(overLimit), maxRead: 16 * 1024}
				}
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, bodyReader)
				if chunked {
					req.ContentLength = -1
				}
				req.Header.Set(TokenHeader, hbTestToken)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(overLimit)))
				rec := httptest.NewRecorder()
				h.edge.ServeHTTP(rec, req)
				ev := h.waitEnd()
				if ev.end != "failed.body" || rec.Code != http.StatusRequestEntityTooLarge || adm.count() != 0 || h.upstreamCount() != 1 {
					t.Fatalf("over limit: ev=%+v code=%d owner=%d upstream=%d", ev, rec.Code, adm.count(), h.upstreamCount())
				}
				if !bytes.Equal(gotUpstream, []byte(overLimit)) {
					t.Fatalf("forwarded oversized body mismatch: len=%d want=%d", len(gotUpstream), len(overLimit))
				}
			})
		})
	}
}

// TestHeartbeatAnsweringPolicyFreshnessRechecks verifies Must 4: policy
// freshness is rechecked after the row lookup, after the boot lookup, and right
// before the owner ask; crossing NotAfter at any of them passes to Python and
// drops the cached row.
func TestHeartbeatAnsweringPolicyFreshnessRechecks(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	pastPolicy := time.Duration(routingsnapshot.PolicyLifetimeSeconds+10) * time.Second

	t.Run("row_lookup_crosses_not_after", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var bootCalls atomic.Int32
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			h.rows.hook = func(_ context.Context, id string) (store.SettleRow, bool, error) {
				h.advance(pastPolicy)
				return row, true, nil
			}
			h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
				bootCalls.Add(1)
				return h.boots.by[kid], true, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(vec.RequestBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			rec := h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || rec.Body.String() != pyBody {
				t.Fatalf("row crosses NotAfter: ev=%+v code=%d body=%s", ev, rec.Code, rec.Body.String())
			}
			if bootCalls.Load() != 0 || adm.count() != 0 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("row crosses NotAfter: boots=%d owner=%d upstream=%d cache=%d",
					bootCalls.Load(), adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("boot_lookup_crosses_not_after_on_accept_and_on_refusal", func(t *testing.T) {
		badStartedBody := hbRewriteRequestField(t, vec.RequestBody, "started_at_ms", int64(253402300800000))
		for _, tc := range []struct {
			name string
			body string
		}{
			{"accept", vec.RequestBody},
			{"pre_owner_refusal", badStartedBody},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: []string{row.WorkspaceID},
						admitter:         adm,
					})
					h.rows.by[row.AuthorizationID] = row
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						h.advance(pastPolicy)
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(tc.body)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, tc.body)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(pyBody))
					})

					rec := h.sendSigned(tc.body)
					ev := h.waitEnd()
					if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || rec.Body.String() != pyBody {
						t.Fatalf("boot crosses NotAfter (%s): ev=%+v code=%d body=%s", tc.name, ev, rec.Code, rec.Body.String())
					}
					if adm.count() != 0 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
						t.Fatalf("boot crosses NotAfter (%s): owner=%d upstream=%d cache=%d",
							tc.name, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
					}
				})
			})
		}
	})

	t.Run("before_owner_ask_crosses_not_after", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row

			// Seed both the open-row cache and the boot cache while policy is fresh.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("seed failed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}

			// Count clock reads on seq 2 so arrival (1), post-body (2),
			// post-row (3), verdictOf (4), and post-boot (5) are all fresh, and
			// ONLY the right-before-owner-ask check (6) sees a stale policy.
			var reads atomic.Int32
			baseNow := h.clock()
			h.edge.cfg.Clock = func() time.Time {
				if reads.Add(1) >= 6 {
					return baseNow.Add(pastPolicy)
				}
				return baseNow
			}
			seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(seq2Body)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			rec := h.sendSigned(seq2Body)
			ev := h.waitEnd()
			if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || rec.Body.String() != pyBody {
				t.Fatalf("before owner ask crosses NotAfter: ev=%+v code=%d body=%s reads=%d",
					ev, rec.Code, rec.Body.String(), reads.Load())
			}
			if adm.count() != 1 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("before owner ask: owner=%d upstream=%d cache=%d, want 1, 1, 0",
					adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("boot_lookup_crosses_snapshot_not_after", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			// Give the snapshot a NotAfter shorter than the policy's NotAfter so
			// advancing by 20s during the boot lookup leaves the policy fresh while
			// expiring the snapshot.
			curSnap := *h.edge.poller.current.Load()
			curSnap.claims.NotAfter = h.clock().Unix() + 10
			h.edge.poller.current.Store(&curSnap)
			h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
				h.advance(20 * time.Second)
				b, ok := h.boots.by[kid]
				return b, ok, nil
			}
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(vec.RequestBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			rec := h.sendSigned(vec.RequestBody)
			ev := h.waitEnd()
			if ev.end != "passed.no_snapshot" || rec.Code != http.StatusOK || adm.count() != 0 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("snapshot expired during boot: ev=%+v code=%d owner=%d upstream=%d cache=%d",
					ev, rec.Code, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("installed_policy_withdrawal_before_owner_ask", func(t *testing.T) {
		seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
		for _, tc := range []struct {
			name        string
			replacement func(h *hbHarness) *heldPolicy
			wantPass    bool
		}{
			{
				name: "maintenance_no_answers",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "workspace_removed",
				replacement: func(h *hbHarness) *heldPolicy {
					other := []string{"ws-other-only"}
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &other})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "rules_removed",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, nil)
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "policy_cleared",
				replacement: func(_ *hbHarness) *heldPolicy {
					return nil
				},
				wantPass: true,
			},
			{
				name: "heartbeats_disabled_retaining_workspace",
				replacement: func(h *hbHarness) *heldPolicy {
					ws := []string{row.WorkspaceID}
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "typed_records_disabled_retaining_workspace",
				replacement: func(h *hbHarness) *heldPolicy {
					ws := []string{row.WorkspaceID}
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, false, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "refreshed_still_names_workspace",
				replacement: func(h *hbHarness) *heldPolicy {
					ws := []string{row.WorkspaceID}
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: false,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: []string{row.WorkspaceID},
						admitter:         adm,
					})
					h.rows.by[row.AuthorizationID] = row

					// Seed cache on seq 1, then drop only the boot cache entry so seq 2
					// blocks in boot lookup while the poller installs a replacement policy.
					h.sendSigned(vec.RequestBody)
					if ev := h.waitEnd(); ev.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seed failed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
					}
					h.edge.mu.Lock()
					delete(h.edge.boots, h.bootKid)
					h.edge.mu.Unlock()

					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						h.edge.policy.current.Store(tc.replacement(h))
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(seq2Body)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(pyBody))
					})

					rec := h.sendSigned(seq2Body)
					ev := h.waitEnd()
					if tc.wantPass {
						if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || rec.Body.String() != pyBody {
							t.Fatalf("%s: ev=%+v code=%d body=%s", tc.name, ev, rec.Code, rec.Body.String())
						}
						if adm.count() != 1 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("%s: owner=%d upstream=%d cache=%d, want 1, 1, 0",
								tc.name, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					} else {
						if ev.end != "answered.accepted" || rec.Code != http.StatusOK {
							t.Fatalf("%s: ev=%+v code=%d", tc.name, ev, rec.Code)
						}
						if adm.count() != 2 || h.upstreamCount() != 0 || h.edge.heartbeats.cache.len() != 1 {
							t.Fatalf("%s: owner=%d upstream=%d cache=%d, want 2, 0, 1",
								tc.name, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					}
				})
			})
		}
	})

	t.Run("installed_policy_change_before_local_refusal", func(t *testing.T) {
		badStartedBody := hbRewriteRequestField(t, vec.RequestBody, "started_at_ms", int64(253402300800000))
		ws := []string{row.WorkspaceID}
		for _, tc := range []struct {
			name        string
			initTyped   bool
			body        string
			replacement func(h *hbHarness) *heldPolicy
			wantPass    bool
			wantEnd     string
			wantCode    int
		}{
			{
				name:      "maintenance_withdrawal_blocks_local_400",
				initTyped: true,
				body:      badStartedBody,
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name:      "heartbeats_disabled_blocks_local_400",
				initTyped: true,
				body:      badStartedBody,
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name:      "typed_records_disabled_blocks_local_400",
				initTyped: true,
				body:      badStartedBody,
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, false, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name:      "typed_records_enabled_blocks_local_out_of_cohort",
				initTyped: false,
				body:      vec.RequestBody,
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name:      "refreshed_matching_switches_still_answers_local_400",
				initTyped: true,
				body:      badStartedBody,
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: false,
				wantEnd:  "answered." + edgeheartbeat.ReasonBadStartedAt,
				wantCode: http.StatusBadRequest,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					typedOn := tc.initTyped
					adm := &hbFakeAdmitter{}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
						typedRecords:     &typedOn,
					})
					h.rows.by[row.AuthorizationID] = row
					h.boots.hook = func(_ context.Context, kid string) (Boot, bool, error) {
						h.edge.policy.current.Store(tc.replacement(h))
						b, ok := h.boots.by[kid]
						return b, ok, nil
					}
					const maintenanceBody = `{"error":{"code":503,"message":"maintenance","type":"service_unavailable"}}`
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(tc.body)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, tc.body)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusServiceUnavailable)
						_, _ = w.Write([]byte(maintenanceBody))
					})

					rec := h.sendSigned(tc.body)
					ev := h.waitEnd()
					if tc.wantPass {
						if ev.end != "passed.no_rules" || rec.Code != http.StatusServiceUnavailable || rec.Body.String() != maintenanceBody {
							t.Fatalf("%s: ev=%+v code=%d body=%s", tc.name, ev, rec.Code, rec.Body.String())
						}
						if adm.count() != 0 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("%s: owner=%d upstream=%d cache=%d, want 0, 1, 0",
								tc.name, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					} else {
						if ev.end != tc.wantEnd || rec.Code != tc.wantCode || adm.count() != 0 || h.upstreamCount() != 0 {
							t.Fatalf("%s: ev=%+v code=%d owner=%d upstream=%d", tc.name, ev, rec.Code, adm.count(), h.upstreamCount())
						}
					}
				})
			})
		}
	})

	t.Run("installed_policy_change_before_disabled_503", func(t *testing.T) {
		ws := []string{row.WorkspaceID}
		for _, tc := range []struct {
			name        string
			replacement func(h *hbHarness) *heldPolicy
			wantPass    bool
		}{
			{
				name: "maintenance_withdrawal_blocks_disabled_503",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true, &routingsnapshot.EdgeHeartbeats{})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "heartbeats_reenabled_blocks_disabled_503",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, true, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "typed_records_changed_blocks_disabled_503",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, false, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: true,
			},
			{
				name: "policy_cleared_blocks_disabled_503",
				replacement: func(_ *hbHarness) *heldPolicy {
					return nil
				},
				wantPass: true,
			},
			{
				name: "refreshed_still_disabled_answers_503",
				replacement: func(h *hbHarness) *heldPolicy {
					p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-1, false, true, &routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
					return &heldPolicy{policy: p, claims: c}
				},
				wantPass: false,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					hbOff := false
					adm := &hbFakeAdmitter{}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
						heartbeatEnabled: &hbOff,
					})
					h.rows.by[row.AuthorizationID] = row
					h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
						h.edge.policy.current.Store(tc.replacement(h))
						return row, true, nil
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(vec.RequestBody)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
						}
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusOK)
						_, _ = w.Write([]byte(pyBody))
					})

					rec := h.sendSigned(vec.RequestBody)
					ev := h.waitEnd()
					if tc.wantPass {
						if ev.end != "passed.no_rules" || rec.Code != http.StatusOK || rec.Body.String() != pyBody {
							t.Fatalf("%s: ev=%+v code=%d body=%s", tc.name, ev, rec.Code, rec.Body.String())
						}
						if adm.count() != 0 || h.upstreamCount() != 1 || h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("%s: owner=%d upstream=%d cache=%d, want 0, 1, 0",
								tc.name, adm.count(), h.upstreamCount(), h.edge.heartbeats.cache.len())
						}
					} else {
						if ev.end != "answered."+edgeheartbeat.ReasonHeartbeatsDisabled ||
							rec.Code != http.StatusServiceUnavailable || adm.count() != 0 || h.upstreamCount() != 0 {
							t.Fatalf("%s: ev=%+v code=%d owner=%d upstream=%d", tc.name, ev, rec.Code, adm.count(), h.upstreamCount())
						}
						if h.edge.heartbeats.cache.len() != 0 {
							t.Fatalf("%s: a row stayed cached after the edge answered 503: %d", tc.name, h.edge.heartbeats.cache.len())
						}
					}
				})
			})
		}
	})

	t.Run("post_forward_cache_eviction_on_early_answering_exits", func(t *testing.T) {
		seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
		seq3Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(3))
		ws := []string{row.WorkspaceID}

		type earlyOutcome struct {
			name          string
			status        int
			refusalBy     string
			respBody      string
			wantCacheLeft int
		}
		outcomes := []earlyOutcome{
			{
				name:          "already_terminal_forgets_reloaded_row",
				status:        http.StatusConflict,
				refusalBy:     "python",
				respBody:      pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
				wantCacheLeft: 0,
			},
			{
				name:          "python_accept_keeps_reloaded_row",
				status:        http.StatusOK,
				respBody:      pyBody,
				wantCacheLeft: 1,
			},
		}

		for _, out := range outcomes {
			t.Run("policy_expired_during_upload_"+out.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
					})
					h.rows.by[row.AuthorizationID] = row

					// Seed cache on seq 1 while policy is fresh.
					h.sendSigned(vec.RequestBody)
					if ev1 := h.waitEnd(); ev1.end != "answered.accepted" || h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seq 1 seed: ev=%+v cache=%d", ev1, h.edge.heartbeats.cache.len())
					}

					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(seq2Body)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
						}
						if h.edge.heartbeats.cache.len() != 0 {
							t.Errorf("cache len before concurrent reload = %d, want 0", h.edge.heartbeats.cache.len())
						}
						// Install a refreshed policy and reload the open row concurrently.
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true,
							&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						rec3 := h.sendSigned(seq3Body)
						if ev3 := h.waitEnd(); ev3.end != "answered.accepted" || rec3.Code != http.StatusOK {
							t.Errorf("concurrent reload seq 3: ev=%+v code=%d", ev3, rec3.Code)
						}
						if h.edge.heartbeats.cache.len() != 1 {
							t.Errorf("cache len after concurrent reload = %d, want 1", h.edge.heartbeats.cache.len())
						}
						w.Header().Set("Content-Type", "application/json")
						if out.refusalBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, out.refusalBy)
						}
						w.WriteHeader(out.status)
						_, _ = w.Write([]byte(out.respBody))
					})

					pr, pw := io.Pipe()
					req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
					req.Header.Set(TokenHeader, hbTestToken)
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(seq2Body)))
					rec := httptest.NewRecorder()
					done := make(chan struct{})
					go func() {
						defer close(done)
						h.edge.ServeHTTP(rec, req)
					}()
					mid := len(seq2Body) / 2
					if _, err := pw.Write([]byte(seq2Body[:mid])); err != nil {
						t.Fatal(err)
					}
					h.advance(pastPolicy)
					if _, err := pw.Write([]byte(seq2Body[mid:])); err != nil {
						t.Fatal(err)
					}
					if err := pw.Close(); err != nil {
						t.Fatal(err)
					}
					<-done
					ev2 := h.waitEnd()
					if ev2.end != "passed.no_rules" || rec.Code != out.status {
						t.Fatalf("upload expiry: ev=%+v code=%d, want passed.no_rules/%d", ev2, rec.Code, out.status)
					}
					if h.edge.heartbeats.cache.len() != out.wantCacheLeft {
						t.Fatalf("cache len after upload expiry (%s) = %d, want %d",
							out.name, h.edge.heartbeats.cache.len(), out.wantCacheLeft)
					}
				})
			})

			t.Run("policy_expired_during_row_lookup_"+out.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
					})
					h.rows.by[row.AuthorizationID] = row
					var expiredOnce atomic.Bool
					h.rows.hook = func(_ context.Context, _ string) (store.SettleRow, bool, error) {
						if expiredOnce.CompareAndSwap(false, true) {
							h.advance(pastPolicy)
						}
						return row, true, nil
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(vec.RequestBody)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
						}
						if h.edge.heartbeats.cache.len() != 0 {
							t.Errorf("cache len before concurrent reload = %d, want 0", h.edge.heartbeats.cache.len())
						}
						p, c, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true,
							&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
						h.edge.policy.current.Store(&heldPolicy{policy: p, claims: c})
						rec2 := h.sendSigned(seq2Body)
						if ev2 := h.waitEnd(); ev2.end != "answered.accepted" || rec2.Code != http.StatusOK {
							t.Errorf("concurrent reload seq 2: ev=%+v code=%d", ev2, rec2.Code)
						}
						if h.edge.heartbeats.cache.len() != 1 {
							t.Errorf("cache len after concurrent reload = %d, want 1", h.edge.heartbeats.cache.len())
						}
						w.Header().Set("Content-Type", "application/json")
						if out.refusalBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, out.refusalBy)
						}
						w.WriteHeader(out.status)
						_, _ = w.Write([]byte(out.respBody))
					})

					rec := h.sendSigned(vec.RequestBody)
					ev := h.waitEnd()
					if ev.end != "passed.no_rules" || rec.Code != out.status {
						t.Fatalf("row lookup expiry: ev=%+v code=%d, want passed.no_rules/%d", ev, rec.Code, out.status)
					}
					if h.edge.heartbeats.cache.len() != out.wantCacheLeft {
						t.Fatalf("cache len after row lookup expiry (%s) = %d, want %d",
							out.name, h.edge.heartbeats.cache.len(), out.wantCacheLeft)
					}
				})
			})

			t.Run("cached_row_upgrade_unreadable_"+out.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					h := newHeartbeatHarness(t, hbOpts{
						answerWorkspaces: ws,
						admitter:         adm,
					})
					h.rows.by[row.AuthorizationID] = row

					// Seed the cache with a non-answer parsed row whose stored raw row
					// cannot be upgraded by ParseRowForAnswer.
					nonAnswerRow, st := edgeheartbeat.ParseRow(row)
					if st != edgeheartbeat.RowOK || nonAnswerRow == nil || nonAnswerRow.Admission != "" {
						t.Fatalf("ParseRow: st=%v row=%+v", st, nonAnswerRow)
					}
					corruptRaw := row
					corruptRaw.Payload = spanner.NullString{StringVal: "{not json", Valid: true}
					_, _, _, fl, _, _ := h.edge.heartbeats.cache.lookupOrJoin(row.AuthorizationID, h.clock(), time.Second)
					defer fl.cancel()
					h.edge.heartbeats.cache.finishFlight(row.AuthorizationID, fl, nonAnswerRow, corruptRaw, h.clock())
					if h.edge.heartbeats.cache.len() != 1 {
						t.Fatalf("seed cache len = %d, want 1", h.edge.heartbeats.cache.len())
					}

					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
						if !bytes.Equal(body, []byte(vec.RequestBody)) {
							t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
						}
						if h.edge.heartbeats.cache.len() != 0 {
							t.Errorf("cache len before concurrent reload = %d, want 0", h.edge.heartbeats.cache.len())
						}
						rec2 := h.sendSigned(seq2Body)
						if ev2 := h.waitEnd(); ev2.end != "answered.accepted" || rec2.Code != http.StatusOK {
							t.Errorf("concurrent reload seq 2: ev=%+v code=%d", ev2, rec2.Code)
						}
						if h.edge.heartbeats.cache.len() != 1 {
							t.Errorf("cache len after concurrent reload = %d, want 1", h.edge.heartbeats.cache.len())
						}
						w.Header().Set("Content-Type", "application/json")
						if out.refusalBy != "" {
							w.Header().Set(heartbeatRefusalByHeader, out.refusalBy)
						}
						w.WriteHeader(out.status)
						_, _ = w.Write([]byte(out.respBody))
					})

					rec := h.sendSigned(vec.RequestBody)
					ev := h.waitEnd()
					if ev.end != "passed.row_unreadable" || rec.Code != out.status {
						t.Fatalf("upgrade unreadable: ev=%+v code=%d, want passed.row_unreadable/%d", ev, rec.Code, out.status)
					}
					if h.edge.heartbeats.cache.len() != out.wantCacheLeft {
						t.Fatalf("cache len after upgrade unreadable (%s) = %d, want %d",
							out.name, h.edge.heartbeats.cache.len(), out.wantCacheLeft)
					}
				})
			})
		}
	})
}

// TestHeartbeatAnsweringMissingBootPassesAndForgetsCache verifies Must 5: a
// missing boot (including a cached negative boot miss after registration, and
// a missing boot with a mismatched kid) passes to Python and drops the cached
// row rather than answering 401 locally.
func TestHeartbeatAnsweringMissingBootPassesAndForgetsCache(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	t.Run("cached_boot_miss_after_registration_passes_to_python_and_drops_row", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			savedBoot := h.boots.by[h.bootKid]

			// Seed the open-row cache on seq 1 while the boot is present.
			rec1 := h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "answered.accepted" || rec1.Code != http.StatusOK || h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("seq 1 seed: ev=%+v code=%d cache=%d", ev, rec1.Code, h.edge.heartbeats.cache.len())
			}

			// Expire the boot cache, make the boot lookup return not-found once
			// (caching a 1-minute miss in e.boots), then register the boot again.
			h.advance(15 * time.Minute)
			// Refresh policy and snapshot at the new clock.
			ws := []string{row.WorkspaceID}
			pol, polClaims, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true,
				&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &ws})
			h.edge.policy.current.Store(&heldPolicy{policy: pol, claims: polClaims})
			h.boots.mu.Lock()
			delete(h.boots.by, h.bootKid)
			h.boots.mu.Unlock()

			seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(seq2Body)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, seq2Body)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})

			rec2 := h.sendSigned(seq2Body)
			ev2 := h.waitEnd()
			if ev2.end != "passed.boot_missing" || rec2.Code != http.StatusOK || rec2.Body.String() != pyBody {
				t.Fatalf("missing boot seq 2: ev=%+v code=%d body=%s", ev2, rec2.Code, rec2.Body.String())
			}
			if h.upstreamCount() != 1 || adm.count() != 1 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("missing boot seq 2: upstream=%d owner=%d cache=%d, want 1, 1, 0",
					h.upstreamCount(), adm.count(), h.edge.heartbeats.cache.len())
			}

			// Boot is now registered in Spanner, but e.boots still holds the cached
			// miss for 1 minute. A follow-up heartbeat MUST still pass to Python
			// instead of returning a local 401.
			h.boots.mu.Lock()
			h.boots.by[h.bootKid] = savedBoot
			h.boots.mu.Unlock()
			h.advance(10 * time.Second)
			rec3 := h.sendSigned(seq2Body)
			ev3 := h.waitEnd()
			if ev3.end != "passed.boot_missing" || rec3.Code != http.StatusOK || h.upstreamCount() != 2 || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cached boot miss after registration: ev=%+v code=%d upstream=%d cache=%d",
					ev3, rec3.Code, h.upstreamCount(), h.edge.heartbeats.cache.len())
			}
		})
	})

	t.Run("missing_boot_with_mismatched_kid_passes_never_401", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				if !bytes.Equal(body, []byte(vec.RequestBody)) {
					t.Errorf("forwarded body mismatch: got %q, want %q", body, vec.RequestBody)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusUnauthorized, edgeheartbeat.ReasonBootNotAccepted)))
			})
			hdrs := map[string][]string{
				BootHeader: {hbSignBoot(h.otherPrv, "boot-unregistered", heartbeatPath, []byte(vec.RequestBody))},
			}
			rec := h.send(heartbeatPath, vec.RequestBody, hdrs)
			ev := h.waitEnd()
			if ev.end != "passed.boot_missing" || rec.Code != http.StatusUnauthorized || h.upstreamCount() != 1 || adm.count() != 0 {
				t.Fatalf("mismatched unregistered kid: ev=%+v code=%d upstream=%d owner=%d",
					ev, rec.Code, h.upstreamCount(), adm.count())
			}
		})
	})
}

// TestHeartbeatAnsweringResponseHeadersAndRequestID verifies Should 7:
// answered heartbeats carry Python's middleware headers and echo valid
// X-Request-Id values while minting a 32-hex UUID4 when absent, invalid, or
// listed as hop-by-hop.
func TestHeartbeatAnsweringResponseHeadersAndRequestID(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	isUUID4Hex := func(s string) bool {
		if len(s) != 32 {
			return false
		}
		if _, err := hex.DecodeString(s); err != nil || s != strings.ToLower(s) {
			return false
		}
		return s[12] == '4' && strings.ContainsRune("89ab", rune(s[16]))
	}

	for _, tc := range []struct {
		name     string
		headers  map[string][]string
		wantEcho string
	}{
		{"echo_valid", map[string][]string{"X-Request-Id": {"hb-42"}}, "hb-42"},
		{"echo_trimmed", map[string][]string{"X-Request-Id": {"  hb_42-ok\t"}}, "hb_42-ok"},
		{"absent_mints_uuid", nil, ""},
		{"invalid_chars_mints_uuid", map[string][]string{"X-Request-Id": {"hb 42!"}}, ""},
		{"too_long_mints_uuid", map[string][]string{"X-Request-Id": {strings.Repeat("a", 65)}}, ""},
		{"hop_by_hop_mints_uuid", map[string][]string{"X-Request-Id": {"hb-42"}, "Connection": {"X-Request-Id"}}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return hbAcceptedAnswer(deadline, hb)
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{row.WorkspaceID},
					admitter:         adm,
				})
				h.rows.by[row.AuthorizationID] = row
				rec := h.sendSigned(vec.RequestBody, tc.headers)
				ev := h.waitEnd()
				if ev.end != "answered.accepted" || rec.Code != http.StatusOK {
					t.Fatalf("ev=%+v code=%d", ev, rec.Code)
				}
				if got := rec.Header().Get("Strict-Transport-Security"); got != "max-age=63072000; includeSubDomains" {
					t.Fatalf("HSTS = %q", got)
				}
				if got := rec.Header().Get("X-Content-Type-Options"); got != "nosniff" {
					t.Fatalf("X-Content-Type-Options = %q", got)
				}
				if got := rec.Header().Get("Referrer-Policy"); got != "strict-origin-when-cross-origin" {
					t.Fatalf("Referrer-Policy = %q", got)
				}
				if got := rec.Header().Get("X-Frame-Options"); got != "SAMEORIGIN" {
					t.Fatalf("X-Frame-Options = %q", got)
				}
				gotID := rec.Header().Get(edgeheartbeat.RequestIDHeader)
				if tc.wantEcho != "" {
					if gotID != tc.wantEcho {
						t.Fatalf("%s = %q, want %q", edgeheartbeat.RequestIDHeader, gotID, tc.wantEcho)
					}
				} else if !isUUID4Hex(gotID) {
					t.Fatalf("%s = %q, want 32-hex lowercase UUID4", edgeheartbeat.RequestIDHeader, gotID)
				}
			})
		})
	}
}

// TestHeartbeatAnsweringRowWorkOnlyForNamedWorkspace verifies Should 8: raw
// pricing objects and admission hashes are computed and retained only on the
// answering path for a non-held-back named workspace, and a row cached while
// answering was off still upgrades cleanly once answering turns on.
func TestHeartbeatAnsweringRowWorkOnlyForNamedWorkspace(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	findAuthID := func(prefix string, wantHeld bool) string {
		for i := 0; ; i++ {
			id := fmt.Sprintf("%s-%d", prefix, i)
			if marks.HeldBack(id, marks.StepHeartbeatAnswers) == wantHeld {
				return id
			}
		}
	}
	makeRowAndBody := func(t *testing.T, authID, workspaceID string) (store.SettleRow, string) {
		t.Helper()
		r := hbRowCopy(t, baseRow, func(sr *store.SettleRow, obj *pyjson.Object) {
			sr.AuthorizationID = authID
			sr.WorkspaceID = workspaceID
			hbSetObjectField(obj, "id", authID)
			hbSetObjectField(obj, "workspace_id", workspaceID)
		})
		return r, hbRewriteRequestField(t, vec.RequestBody, "authorization_id", authID)
	}

	assertAnswerFields := func(t *testing.T, h *hbHarness, authID string, wantPresent bool) {
		t.Helper()
		cached, _, ok := h.edge.heartbeats.cache.get(authID, h.clock())
		if !ok || cached == nil {
			t.Fatalf("%s not in cache", authID)
		}
		if (cached.Admission != "") != wantPresent {
			t.Fatalf("%s Admission present=%v (%q), want %v", authID, cached.Admission != "", cached.Admission, wantPresent)
		}
		for _, cand := range cached.PricingSnapshot.Candidates {
			if (cand.Raw != nil) != wantPresent {
				t.Fatalf("%s candidate %s Raw present=%v, want %v", authID, cand.EndpointID, cand.Raw != nil, wantPresent)
			}
		}
	}

	bubble.Test(t, func(t *testing.T) {
		namedAuth := findAuthID("gwa-s8-named", false)
		unnamedAuth := findAuthID("gwa-s8-unnamed", false)
		heldAuth := findAuthID("gwa-s8-held", true)
		namedRow, namedBody := makeRowAndBody(t, namedAuth, "ws-named")
		unnamedRow, unnamedBody := makeRowAndBody(t, unnamedAuth, "ws-unnamed")
		heldRow, heldBody := makeRowAndBody(t, heldAuth, "ws-named")

		adm := &hbFakeAdmitter{
			fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
				return hbAcceptedAnswer(deadline, hb)
			},
		}
		h := newHeartbeatHarness(t, hbOpts{
			answerWorkspaces: []string{"ws-named"},
			admitter:         adm,
		})
		h.rows.by[namedAuth] = namedRow
		h.rows.by[unnamedAuth] = unnamedRow
		h.rows.by[heldAuth] = heldRow
		var wantForwarded string
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
			if !bytes.Equal(body, []byte(wantForwarded)) {
				t.Errorf("forwarded body mismatch:\ngot:  %q\nwant: %q", body, wantForwarded)
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(pyBody))
		})

		// Unnamed workspace: comparison path does not compute Admission or keep Raw.
		wantForwarded = unnamedBody
		h.sendSigned(unnamedBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("unnamed end = %+v", ev)
		}
		assertAnswerFields(t, h, unnamedAuth, false)

		// Held-back hundredth of a named workspace: does not compute Admission or keep Raw.
		wantForwarded = heldBody
		h.sendSigned(heldBody)
		if ev := h.waitEnd(); ev.end != "same" {
			t.Fatalf("held end = %+v", ev)
		}
		assertAnswerFields(t, h, heldAuth, false)

		// Named non-held-back workspace: computes Admission and keeps Raw.
		h.sendSigned(namedBody)
		if ev := h.waitEnd(); ev.end != "answered.accepted" {
			t.Fatalf("named end = %+v", ev)
		}
		assertAnswerFields(t, h, namedAuth, true)

		// Turn answering on for ws-unnamed while its non-answer row is still cached:
		// the cached row upgrades in place and answers locally.
		wsAll := []string{"ws-named", "ws-unnamed"}
		newPol, newClaims, _ := buildSignedPolicy(t, h.snapPrv, h.snapKid, h.clock().Unix()-5, true, true,
			&routingsnapshot.EdgeHeartbeats{AnswerWorkspaces: &wsAll})
		h.edge.policy.current.Store(&heldPolicy{policy: newPol, claims: newClaims})
		seq2Unnamed := hbRewriteRequestField(t, unnamedBody, "seq", int64(2))
		rec := h.sendSigned(seq2Unnamed)
		if ev := h.waitEnd(); ev.end != "answered.accepted" || rec.Code != http.StatusOK {
			t.Fatalf("upgraded unnamed seq 2: ev=%+v code=%d", ev, rec.Code)
		}
		assertAnswerFields(t, h, unnamedAuth, true)

		// Subsequent heartbeats reuse the upgraded cached entry without rereading Spanner.
		seq3Unnamed := hbRewriteRequestField(t, unnamedBody, "seq", int64(3))
		rec3 := h.sendSigned(seq3Unnamed)
		if ev := h.waitEnd(); ev.end != "answered.accepted" || rec3.Code != http.StatusOK {
			t.Fatalf("upgraded unnamed seq 3: ev=%+v code=%d", ev, rec3.Code)
		}
		if h.rows.readCount(unnamedAuth) != 1 {
			t.Fatalf("unnamed reads = %d, want 1", h.rows.readCount(unnamedAuth))
		}
		assertAnswerFields(t, h, unnamedAuth, true)
	})

	t.Run("cache_upgrade_preserves_concurrent_invalidation_and_replacement", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			now := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
			c := newHeartbeatRowCache(8)
			prev, st := edgeheartbeat.ParseRow(baseRow)
			if st != edgeheartbeat.RowOK || prev == nil {
				t.Fatalf("ParseRow status=%v", st)
			}
			upgraded, st := edgeheartbeat.ParseRowForAnswer(baseRow)
			if st != edgeheartbeat.RowOK || upgraded == nil {
				t.Fatalf("ParseRowForAnswer status=%v", st)
			}

			// Forget before upgrade must not resurrect the entry.
			_, _, _, f1, _, _ := c.lookupOrJoin(baseRow.AuthorizationID, now, time.Second)
			defer f1.cancel()
			c.finishFlight(baseRow.AuthorizationID, f1, prev, baseRow, now)
			c.forget(baseRow.AuthorizationID)
			c.upgrade(baseRow.AuthorizationID, prev, upgraded)
			if _, _, ok := c.get(baseRow.AuthorizationID, now); ok {
				t.Fatal("upgrade resurrected a forgotten cache entry")
			}

			// Replacement before upgrade must keep the newer entry.
			_, _, _, f2, _, _ := c.lookupOrJoin(baseRow.AuthorizationID, now, time.Second)
			defer f2.cancel()
			c.finishFlight(baseRow.AuthorizationID, f2, prev, baseRow, now)
			newer, _ := edgeheartbeat.ParseRowForAnswer(baseRow)
			c.forget(baseRow.AuthorizationID)
			_, _, _, f3, _, _ := c.lookupOrJoin(baseRow.AuthorizationID, now, time.Second)
			defer f3.cancel()
			c.finishFlight(baseRow.AuthorizationID, f3, newer, baseRow, now)
			c.upgrade(baseRow.AuthorizationID, prev, upgraded)
			got, _, ok := c.get(baseRow.AuthorizationID, now)
			if !ok || got != newer {
				t.Fatalf("upgrade overwrote newer cache entry: ok=%v same=%v", ok, got == newer)
			}
		})
	})
}

type hbFailingWriter struct {
	hdr       http.Header
	code      int
	err       error
	shortByte bool
}

func (w *hbFailingWriter) Header() http.Header {
	if w.hdr == nil {
		w.hdr = http.Header{}
	}
	return w.hdr
}

func (w *hbFailingWriter) WriteHeader(code int) { w.code = code }

func (w *hbFailingWriter) Write(p []byte) (int, error) {
	if w.shortByte && len(p) > 0 {
		return len(p) - 1, nil
	}
	return 0, w.err
}

type hbChunkedReader struct {
	r       io.Reader
	maxRead int
}

func (c *hbChunkedReader) Read(p []byte) (int, error) {
	if len(p) > c.maxRead {
		p = p[:c.maxRead]
	}
	return c.r.Read(p)
}

// TestHeartbeatSwitchedOffKeepsMainBehaviour verifies that with no answering
// workspaces or percent named, step 13 keeps main's maxBody limit, records
// failed.busy on a 5 MiB request when slots are full and invalidates the cache
// on Python's 413, and compares 5 MiB bodies when a slot is free.
func TestHeartbeatSwitchedOffKeepsMainBehaviour(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	pyBody := pythonAcceptBody(vec.Expect.Seq, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	const fiveMiB = 5 << 20
	fiveMiBBody := vec.RequestBody + strings.Repeat(" ", fiveMiB-len(vec.RequestBody))

	t.Run("five_mib_when_busy_records_failed_busy_and_drops_cache_on_413", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{atOnce: 1, admitter: adm})
			h.rows.by[row.AuthorizationID] = row
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			// Seed cache with a normal step-13 comparison.
			h.sendSigned(vec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" || h.edge.heartbeats.cache.len() != 1 {
				t.Fatalf("seed: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			// Wait for the comparison goroutine's deferred slot release before taking
			// the sole slot.
			h.waitInflight()

			// Occupy the single comparison slot, then send a 5 MiB JSON heartbeat.
			slot := h.edge.heartbeats.acquireSlot()
			if slot == nil {
				t.Fatal("failed to acquire slot")
			}
			defer slot.release()
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`{"error":{"code":413,"message":"Request body is too large","type":"payload_too_large","source":"router"}}`))
			})
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(fiveMiBBody))
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)
			ev := h.waitEnd()
			if ev.end != "failed.busy" || rec.Code != http.StatusRequestEntityTooLarge {
				t.Fatalf("5 MiB busy: ev=%+v code=%d, want failed.busy/413", ev, rec.Code)
			}
			if h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("cache len = %d after busy 413, want 0", h.edge.heartbeats.cache.len())
			}
			if adm.count() != 0 {
				t.Fatalf("switched-off path called admitter %d times, want 0", adm.count())
			}
		})
	})

	for _, chunked := range []bool{false, true} {
		name := "five_mib_declared_compares_under_maxBody"
		if chunked {
			name = "five_mib_chunked_compares_under_maxBody"
		}
		t.Run(name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{}
				h := newHeartbeatHarness(t, hbOpts{admitter: adm})
				h.rows.by[row.AuthorizationID] = row
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
					if len(body) != fiveMiB {
						t.Errorf("upstream body len = %d, want %d", len(body), fiveMiB)
					}
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyBody))
				})
				req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, strings.NewReader(fiveMiBBody))
				if chunked {
					req.ContentLength = -1
				}
				req.Header.Set(TokenHeader, hbTestToken)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(fiveMiBBody)))
				rec := httptest.NewRecorder()
				h.edge.ServeHTTP(rec, req)
				ev := h.waitEnd()
				if ev.end != "same" || rec.Code != http.StatusOK || adm.count() != 0 {
					t.Fatalf("5 MiB free slot: ev=%+v code=%d owner=%d, want same/200/0", ev, rec.Code, adm.count())
				}
			})
		})
	}
}

// TestHeartbeatAnsweringUploadDeadline verifies that answering mode enforces
// Python's 30 s total upload deadline (408 matching Python's middleware status,
// exact body, and headers with Connection: close and failed.body), writes its
// own 400 for broken uploads through writeHeartbeatAnswer, clears the deadline
// after normal reads so keep-alive connections stay reusable, and handles
// non-SetReadDeadline ResponseWriters.
func TestHeartbeatAnsweringUploadDeadline(t *testing.T) {
	vf, err := loadedHeartbeatVectors()
	if err != nil {
		t.Fatal(err)
	}
	want408 := hbVerdictExpect{
		Status:          vf.BodyReadTimeout.Status,
		ResponseBody:    vf.BodyReadTimeout.ResponseBody,
		ResponseHeaders: vf.BodyReadTimeout.ResponseHeaders,
	}
	reqID408 := vf.BodyReadTimeout.RequestHeaders["X-Request-Id"]
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	row := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))

	t.Run("stalled_upload_returns_408_and_closes", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
				atOnce:           1,
			})
			h.rows.by[row.AuthorizationID] = row
			srv, pl := newPipeServer(18083, false, nil, h.edge)
			defer srv.Close()

			conn, err := pl.dial(context.Background(), "tcp", srv.Listener.Addr().String())
			if err != nil {
				t.Fatalf("dial: %v", err)
			}
			defer conn.Close()

			mid := len(vec.RequestBody) / 2
			bootSig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody))
			rawReq := fmt.Sprintf(
				"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Type: application/json\r\nX-Request-Id: %s\r\n%s: %s\r\nContent-Length: %d\r\n\r\n%s",
				heartbeatPath, TokenHeader, hbTestToken, reqID408, BootHeader, bootSig, len(vec.RequestBody), vec.RequestBody[:mid],
			)
			if _, err := io.WriteString(conn, rawReq); err != nil {
				t.Fatalf("write partial request: %v", err)
			}
			var rawWire bytes.Buffer
			resp, err := http.ReadResponse(bufio.NewReader(io.TeeReader(conn, &rawWire)), nil)
			if err != nil {
				t.Fatalf("ReadResponse: %v", err)
			}
			respBody, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()

			ev := h.waitEnd()
			h.waitInflight()
			if !resp.Close || !bytes.Contains(rawWire.Bytes(), []byte("\r\nConnection: close\r\n")) {
				t.Fatalf("stalled upload did not send Connection: close: close=%v wire=%q", resp.Close, rawWire.Bytes())
			}
			// http.ReadResponse moves Connection: close into resp.Close.
			gotHdr := resp.Header.Clone()
			gotHdr.Set("Connection", "close")
			hbAssertWireReply(t, resp.StatusCode, gotHdr, string(respBody), want408, vf.OmittedResponseHeaders)
			if ev.end != "failed.body" || adm.count() != 0 || h.upstreamCount() != 0 {
				t.Fatalf("stalled upload: ev=%+v owner=%d upstream=%d", ev, adm.count(), h.upstreamCount())
			}
			// Slot must be released after the timed-out request.
			slot := h.edge.heartbeats.acquireSlot()
			if slot == nil {
				t.Fatal("slot remained held after upload timeout")
			}
			slot.release()
		})
	})

	t.Run("trickle_upload_exceeding_total_deadline_returns_408", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			srv, pl := newPipeServer(18084, false, nil, h.edge)
			defer srv.Close()

			conn, err := pl.dial(context.Background(), "tcp", srv.Listener.Addr().String())
			if err != nil {
				t.Fatalf("dial: %v", err)
			}
			defer conn.Close()

			// Send a complete valid signed heartbeat split into four chunks spaced
			// 11 s apart (0 s, 11 s, 22 s, 33 s plus the terminal zero chunk). A
			// sliding idle timeout of 30 s would accept this request at 33 s; the
			// total upload deadline must end it at exactly heartbeatBodyReadTimeout.
			bootSig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody))
			rawHdr := fmt.Sprintf(
				"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Type: application/json\r\nX-Request-Id: %s\r\n%s: %s\r\nTransfer-Encoding: chunked\r\n\r\n",
				heartbeatPath, TokenHeader, hbTestToken, reqID408, BootHeader, bootSig,
			)
			started := time.Now()
			if _, err := io.WriteString(conn, rawHdr); err != nil {
				t.Fatalf("write headers: %v", err)
			}
			q := len(vec.RequestBody) / 4
			chunks := []string{
				vec.RequestBody[:q],
				vec.RequestBody[q : 2*q],
				vec.RequestBody[2*q : 3*q],
				vec.RequestBody[3*q:],
			}
			stopTrickle := make(chan struct{})
			trickleDone := make(chan struct{})
			go func() {
				defer close(trickleDone)
				for i, chunk := range chunks {
					if i > 0 {
						select {
						case <-time.After(11 * time.Second):
						case <-stopTrickle:
							return
						}
					}
					if _, err := fmt.Fprintf(conn, "%x\r\n%s\r\n", len(chunk), chunk); err != nil {
						return
					}
				}
				_, _ = io.WriteString(conn, "0\r\n\r\n")
			}()

			var rawWire bytes.Buffer
			resp, err := http.ReadResponse(bufio.NewReader(io.TeeReader(conn, &rawWire)), nil)
			elapsed := time.Since(started)
			close(stopTrickle)
			<-trickleDone
			if err != nil {
				t.Fatalf("ReadResponse: %v", err)
			}
			respBody, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()

			ev := h.waitEnd()
			if elapsed != heartbeatBodyReadTimeout {
				t.Fatalf("408 arrived at %v, want total deadline %v", elapsed, heartbeatBodyReadTimeout)
			}
			if !resp.Close || !bytes.Contains(rawWire.Bytes(), []byte("\r\nConnection: close\r\n")) {
				t.Fatalf("trickle upload did not send Connection: close: close=%v wire=%q", resp.Close, rawWire.Bytes())
			}
			// http.ReadResponse moves Connection: close into resp.Close.
			gotHdr := resp.Header.Clone()
			gotHdr.Set("Connection", "close")
			hbAssertWireReply(t, resp.StatusCode, gotHdr, string(respBody), want408, vf.OmittedResponseHeaders)
			if ev.end != "failed.body" || adm.count() != 0 || h.upstreamCount() != 0 {
				t.Fatalf("trickle upload: ev=%+v owner=%d upstream=%d", ev, adm.count(), h.upstreamCount())
			}
		})
	})

	t.Run("broken_upload_returns_400_with_heartbeat_writer", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			// Python has no HTTP answer when an upload breaks off on the wire
			// (Uvicorn closes the connection on EOF without delivering an ASGI
			// response). The edge keeps its own 400 and writes it through
			// writeHeartbeatAnswer so the error key order, request id, and
			// security headers match Python's other heartbeat replies.
			adm := &hbFakeAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			req := httptest.NewRequest(
				http.MethodPost,
				"http://edge.internal"+heartbeatPath,
				io.NopCloser(iotest.ErrReader(errors.New("upload broke off"))),
			)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("X-Request-Id", reqID408)
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)

			ev := h.waitEnd()
			wantBody := `{"error":{"code":400,"message":"The request body could not be read","type":"bad_request","source":"router"}}`
			want400 := hbVerdictExpect{
				Status:       http.StatusBadRequest,
				ResponseBody: wantBody,
				ResponseHeaders: map[string]string{
					"content-length":             strconv.Itoa(len(wantBody)),
					"content-type":               "application/json",
					"referrer-policy":            "strict-origin-when-cross-origin",
					"strict-transport-security":  "max-age=63072000; includeSubDomains",
					"x-content-type-options":     "nosniff",
					"x-frame-options":            "SAMEORIGIN",
					"x-trustedrouter-request-id": reqID408,
				},
			}
			hbAssertAnsweredReply(t, rec, want400, vf.OmittedResponseHeaders)
			if ev.end != "failed.body" || adm.count() != 0 || h.upstreamCount() != 0 {
				t.Fatalf("broken upload: ev=%+v owner=%d upstream=%d", ev, adm.count(), h.upstreamCount())
			}
		})
	})

	t.Run("keep_alive_connection_reusable_after_deadline_cleared", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			srv, pl := newPipeServer(18085, false, nil, h.edge)
			defer srv.Close()

			conn, err := pl.dial(context.Background(), "tcp", srv.Listener.Addr().String())
			if err != nil {
				t.Fatalf("dial: %v", err)
			}
			defer conn.Close()
			br := bufio.NewReader(conn)

			sendOnConn := func(body string) *http.Response {
				t.Helper()
				bootSig := hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(body))
				raw := fmt.Sprintf(
					"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Type: application/json\r\n%s: %s\r\nContent-Length: %d\r\n\r\n%s",
					heartbeatPath, TokenHeader, hbTestToken, BootHeader, bootSig, len(body), body,
				)
				if _, err := io.WriteString(conn, raw); err != nil {
					t.Fatalf("write request: %v", err)
				}
				resp, err := http.ReadResponse(br, nil)
				if err != nil {
					t.Fatalf("ReadResponse: %v", err)
				}
				return resp
			}

			resp1 := sendOnConn(vec.RequestBody)
			body1, _ := io.ReadAll(resp1.Body)
			_ = resp1.Body.Close()
			if ev := h.waitEnd(); ev.end != "answered.accepted" || resp1.StatusCode != http.StatusOK || resp1.Close ||
				len(resp1.TransferEncoding) != 0 || resp1.ContentLength != int64(len(body1)) {
				t.Fatalf("req 1: ev=%+v status=%d close=%v te=%v cl=%d len=%d",
					ev, resp1.StatusCode, resp1.Close, resp1.TransferEncoding, resp1.ContentLength, len(body1))
			}

			// Wait past the first request's upload deadline on the bubble clock
			// without advancing h.clock (policy stays fresh); seq 2 on the same
			// connection must succeed if the read deadline was cleared.
			time.Sleep(heartbeatBodyReadTimeout + 5*time.Second)

			resp2 := sendOnConn(seq2Body)
			_, _ = io.ReadAll(resp2.Body)
			_ = resp2.Body.Close()
			if ev := h.waitEnd(); ev.end != "answered.accepted" || resp2.StatusCode != http.StatusOK || adm.count() != 2 {
				t.Fatalf("req 2 on reused conn: ev=%+v status=%d owner=%d", ev, resp2.StatusCode, adm.count())
			}

			// Also verify an oversized chunked body whose unread suffix arrives
			// past heartbeatBodyReadTimeout still streams whole to Python once
			// readHeartbeatBody clears the read deadline.
			suffix := strings.Repeat("z", 1024)
			overPrefix := strings.Repeat("a", maxHeartbeatBody+1)
			var sawOver atomic.Int64
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, body []byte) {
				sawOver.Store(int64(len(body)))
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusRequestEntityTooLarge)
				_, _ = w.Write([]byte(`{"error":{"code":413,"message":"Request body is too large","type":"payload_too_large"}}`))
			})
			overConn, err := pl.dial(context.Background(), "tcp", srv.Listener.Addr().String())
			if err != nil {
				t.Fatalf("dial overflow: %v", err)
			}
			defer overConn.Close()
			overHdr := fmt.Sprintf(
				"POST %s HTTP/1.1\r\nHost: edge.internal\r\n%s: %s\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n",
				heartbeatPath, TokenHeader, hbTestToken, len(overPrefix), overPrefix,
			)
			if _, err := io.WriteString(overConn, overHdr); err != nil {
				t.Fatalf("write overflow prefix: %v", err)
			}
			// Wait past heartbeatBodyReadTimeout on the bubble clock before sending
			// the unread suffix; an uncleared read deadline breaks forwarding.
			time.Sleep(heartbeatBodyReadTimeout + 5*time.Second)
			if _, err := io.WriteString(overConn, fmt.Sprintf("%x\r\n%s\r\n0\r\n\r\n", len(suffix), suffix)); err != nil {
				t.Fatalf("write overflow suffix: %v", err)
			}
			resp3, err := http.ReadResponse(bufio.NewReader(overConn), nil)
			if err != nil {
				t.Fatalf("ReadResponse overflow: %v", err)
			}
			_, _ = io.ReadAll(resp3.Body)
			_ = resp3.Body.Close()
			if ev := h.waitEnd(); ev.end != "failed.body" || resp3.StatusCode != http.StatusRequestEntityTooLarge ||
				sawOver.Load() != int64(len(overPrefix)+len(suffix)) {
				t.Fatalf("overflow after deadline: ev=%+v status=%d saw=%d want=%d",
					ev, resp3.StatusCode, sawOver.Load(), len(overPrefix)+len(suffix))
			}
		})
	})

	t.Run("recorder_fallback_timeout_returns_408", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[row.AuthorizationID] = row
			pr, pw := io.Pipe()
			defer pw.Close()
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, pr)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("X-Request-Id", reqID408)
			rec := httptest.NewRecorder()
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.edge.ServeHTTP(rec, req)
			}()
			if _, err := pw.Write([]byte("{")); err != nil {
				t.Fatal(err)
			}
			<-done
			ev := h.waitEnd()
			hbAssertAnsweredReply(t, rec, want408, vf.OmittedResponseHeaders)
			if ev.end != "failed.body" || adm.count() != 0 {
				t.Fatalf("fallback timeout: ev=%+v owner=%d", ev, adm.count())
			}
		})
	})

	t.Run("recorder_fallback_timeout_eof_after_signed_prefix_returns_408", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return hbAcceptedAnswer(deadline, hb)
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{row.WorkspaceID},
				admitter:         adm,
				atOnce:           1,
			})
			h.rows.by[row.AuthorizationID] = row
			body := &hbEOFAfterCloseBody{
				data:   []byte(vec.RequestBody),
				closed: make(chan struct{}),
			}
			defer body.Close()
			req := httptest.NewRequest(http.MethodPost, "http://edge.internal"+heartbeatPath, body)
			req.ContentLength = -1
			req.Header.Set(TokenHeader, hbTestToken)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("X-Request-Id", reqID408)
			req.Header.Set(BootHeader, hbSignBoot(h.priv, h.bootKid, heartbeatPath, []byte(vec.RequestBody)))
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, req)

			ev := h.waitEnd()
			h.waitInflight()
			hbAssertAnsweredReply(t, rec, want408, vf.OmittedResponseHeaders)
			if ev.end != "failed.body" || adm.count() != 0 || h.upstreamCount() != 0 {
				t.Fatalf("fallback EOF timeout: ev=%+v owner=%d upstream=%d", ev, adm.count(), h.upstreamCount())
			}
			slot := h.edge.heartbeats.acquireSlot()
			if slot == nil {
				t.Fatal("slot remained held after fallback EOF timeout")
			}
			slot.release()
		})
	})
}

type hbEOFAfterCloseBody struct {
	data   []byte
	pos    int
	closed chan struct{}
	once   sync.Once
}

func (b *hbEOFAfterCloseBody) Read(p []byte) (int, error) {
	if b.pos < len(b.data) {
		n := copy(p, b.data[b.pos:])
		b.pos += n
		return n, nil
	}
	<-b.closed
	return 0, io.EOF
}

func (b *hbEOFAfterCloseBody) Close() error {
	b.once.Do(func() { close(b.closed) })
	return nil
}

// TestHeartbeatOwnerDisagreementMinuteReport verifies that every owner verdict
// that is not as the rules have it is counted in the minute report's diffs map
// under its own class (even when the async diff-line queue drops the detail
// line), while ends and totals still count each heartbeat once, and normal
// pass-through owner statuses leave diffs empty.
func TestHeartbeatOwnerDisagreementMinuteReport(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
	pyBody := pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	cases := []struct {
		name      string
		ans       frontdoor.HeartbeatAnswer
		wantEnd   string
		wantDiff  string
		wantLines int
	}{
		{
			name:      "asked_accepted",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: deadline, Hold: nil},
			wantEnd:   "asked.accepted",
			wantDiff:  hbDiffOwnerAccepted,
			wantLines: 1,
		},
		{
			name:      "asked_stale",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Stale, Hold: nil},
			wantEnd:   "asked.stale",
			wantDiff:  hbDiffOwnerStale,
			wantLines: 1,
		},
		{
			name:      "asked_rejected",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected, Hold: nil},
			wantEnd:   "asked.rejected",
			wantDiff:  hbDiffOwnerRejected,
			wantLines: 1,
		},
		{
			name:      "asked_invalid",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Invalid},
			wantEnd:   "asked.invalid",
			wantDiff:  hbDiffOwnerInvalid,
			wantLines: 1,
		},
		{
			name:      "asked_retry_no_diff",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Retry},
			wantEnd:   "asked.retry",
			wantDiff:  "",
			wantLines: 0,
		},
		{
			name:      "asked_decided_no_diff",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.Decided},
			wantEnd:   "asked.decided",
			wantDiff:  "",
			wantLines: 0,
		},
		{
			name:      "asked_deadline_passed_no_diff",
			ans:       frontdoor.HeartbeatAnswer{Status: frontdoor.DeadlinePassed},
			wantEnd:   "asked.deadline_passed",
			wantDiff:  "",
			wantLines: 0,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, _ frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return tc.ans
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					admitter:         adm,
				})
				h.rows.by[baseRow.AuthorizationID] = baseRow
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyBody))
				})

				rec := h.sendSigned(seq2Body)
				ev := h.waitEnd()
				if rec.Code != http.StatusOK || ev.end != tc.wantEnd || ev.diffClass != tc.wantDiff {
					t.Fatalf("code=%d ev=%+v, want 200 end=%q diff=%q", rec.Code, ev, tc.wantEnd, tc.wantDiff)
				}
				h.edge.WaitHeartbeats(context.Background())

				if got := len(h.diffLines()); got != tc.wantLines {
					t.Fatalf("diff lines = %d, want %d", got, tc.wantLines)
				}
				lines := parsedLines(t, h.logs)
				if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
					t.Fatalf("parsed count lines = %+v, want 1 heartbeats line", lines)
				}
				got := lines[0]
				if got.Counts["arrived"] != 1 || got.Counts["answered"] != 0 {
					t.Fatalf("counts = %v, want arrived=1 answered=0", got.Counts)
				}
				if !maps.Equal(got.ByName["ends"], map[string]int64{"asked": 1}) {
					t.Fatalf("ends = %v, want map[asked:1]", got.ByName["ends"])
				}
				wantDiffs := map[string]int64{}
				if tc.wantDiff != "" {
					wantDiffs[tc.wantDiff] = 1
				}
				if !maps.Equal(got.ByName["diffs"], wantDiffs) {
					t.Fatalf("diffs = %v, want %v", got.ByName["diffs"], wantDiffs)
				}

				h.logs.mu.Lock()
				allLogs := append([]string(nil), h.logs.lines...)
				h.logs.mu.Unlock()
				var totalLine string
				for _, l := range allLogs {
					if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
						totalLine = l
					}
				}
				if totalLine == "" {
					t.Fatalf("missing last=1 totals line in %v", allLogs)
				}
				var gotTotals map[string]int64
				if err := json.Unmarshal([]byte(logFields(totalLine)["totals"]), &gotTotals); err != nil {
					t.Fatalf("parse totals: %v", err)
				}
				wantTotals := map[string]int64{"arrived": 1, tc.wantEnd: 1}
				if !maps.Equal(gotTotals, wantTotals) {
					t.Fatalf("totals = %v, want %v", gotTotals, wantTotals)
				}
			})
		})
	}

	t.Run("dropped_diff_line_still_counts_in_minute_diffs", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			adm := &hbFakeAdmitter{
				fn: func(_ context.Context, _ frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: deadline, Hold: nil}
				},
			}
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter:         adm,
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(pyBody))
			})
			// Saturate the async diff queue so writeDiffLine drops the detail line.
			h.edge.heartbeats.lineMu.Lock()
			h.edge.heartbeats.diffQueued = maxHeartbeatLineQueued
			h.edge.heartbeats.lineMu.Unlock()

			rec := h.sendSigned(seq2Body)
			ev := h.waitEnd()
			if rec.Code != http.StatusOK || ev.end != "asked.accepted" || ev.diffClass != hbDiffOwnerAccepted {
				t.Fatalf("code=%d ev=%+v", rec.Code, ev)
			}
			h.edge.heartbeats.lineMu.Lock()
			h.edge.heartbeats.diffQueued = 0
			h.edge.heartbeats.lineMu.Unlock()
			h.edge.WaitHeartbeats(context.Background())

			if got := len(h.diffLines()); got != 0 {
				t.Fatalf("diff lines = %d, want 0 (dropped)", got)
			}
			lines := parsedLines(t, h.logs)
			if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
				t.Fatalf("parsed count lines = %+v", lines)
			}
			if !maps.Equal(lines[0].ByName["ends"], map[string]int64{"asked": 1}) ||
				!maps.Equal(lines[0].ByName["diffs"], map[string]int64{hbDiffOwnerAccepted: 1}) {
				t.Fatalf("minute line = %+v, want ends={asked:1} diffs={owner_accepted:1}", lines[0])
			}
		})
	})
}

// TestHeartbeatAnswerReplayCount verifies that an accepted heartbeat already
// taken by the owner (Hold.Before == Seq) ends as answered.replay while fresh
// accepts end as answered.accepted, with identical HTTP responses.
func TestHeartbeatAnswerReplayCount(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))

	bubble.Test(t, func(t *testing.T) {
		var lastSeq int64
		adm := &hbFakeAdmitter{
			fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
				before := lastSeq
				lastSeq = hb.GatewaySeq
				return frontdoor.HeartbeatAnswer{
					Status:   frontdoor.Accepted,
					Deadline: deadline,
					Hold: &frontdoor.HeartbeatHold{
						Before:   before,
						Counts:   hb.Counts.Clone(),
						Endpoint: hb.Endpoint,
					},
				}
			},
		}
		h := newHeartbeatHarness(t, hbOpts{
			answerWorkspaces: []string{baseRow.WorkspaceID},
			admitter:         adm,
		})
		h.rows.by[baseRow.AuthorizationID] = baseRow

		rec1 := h.sendSigned(vec.RequestBody)
		ev1 := h.waitEnd()
		rec1Replay := h.sendSigned(vec.RequestBody)
		ev1Replay := h.waitEnd()
		rec2 := h.sendSigned(seq2Body)
		ev2 := h.waitEnd()
		rec2Replay := h.sendSigned(seq2Body)
		ev2Replay := h.waitEnd()

		if ev1.end != "answered.accepted" || ev1Replay.end != "answered.replay" ||
			ev2.end != "answered.accepted" || ev2Replay.end != "answered.replay" {
			t.Fatalf("ends = (%q, %q, %q, %q), want (accepted, replay, accepted, replay)",
				ev1.end, ev1Replay.end, ev2.end, ev2Replay.end)
		}
		if rec1.Code != http.StatusOK || rec1Replay.Code != http.StatusOK ||
			rec1.Body.String() != rec1Replay.Body.String() {
			t.Fatalf("seq 1 reply changed on replay: %d %s vs %d %s",
				rec1.Code, rec1.Body.String(), rec1Replay.Code, rec1Replay.Body.String())
		}
		if rec2.Code != http.StatusOK || rec2Replay.Code != http.StatusOK ||
			rec2.Body.String() != rec2Replay.Body.String() {
			t.Fatalf("seq 2 reply changed on replay: %d %s vs %d %s",
				rec2.Code, rec2.Body.String(), rec2Replay.Code, rec2Replay.Body.String())
		}

		h.edge.WaitHeartbeats(context.Background())
		lines := parsedLines(t, h.logs)
		if len(lines) != 1 || lines[0].Of != CountsHeartbeats {
			t.Fatalf("parsed count lines = %+v", lines)
		}
		if lines[0].Counts["answered"] != 4 ||
			!maps.Equal(lines[0].ByName["ends"], map[string]int64{"answered": 4}) ||
			!maps.Equal(lines[0].ByName["reasons"], map[string]int64{"accepted": 2, "replay": 2}) {
			t.Fatalf("minute line = %+v", lines[0])
		}
		h.logs.mu.Lock()
		allLogs := append([]string(nil), h.logs.lines...)
		h.logs.mu.Unlock()
		var totalLine string
		for _, l := range allLogs {
			if strings.HasPrefix(l, heartbeatsTotalPrefix) && strings.Contains(l, " last=1 ") {
				totalLine = l
			}
		}
		var gotTotals map[string]int64
		if err := json.Unmarshal([]byte(logFields(totalLine)["totals"]), &gotTotals); err != nil {
			t.Fatalf("parse totals: %v", err)
		}
		wantTotals := map[string]int64{"arrived": 4, "answered.accepted": 2, "answered.replay": 2}
		if !maps.Equal(gotTotals, wantTotals) {
			t.Fatalf("totals = %v, want %v", gotTotals, wantTotals)
		}
	})
}

// heartbeatTotals gives the counts of each line of the heartbeats' totals, in order.
func heartbeatTotals(t *testing.T, logs *logLines) []map[string]int64 {
	t.Helper()
	return heartbeatCounts(t, logs, "totals")
}

// heartbeatCounts gives the counts by one name of each line of totals.
func heartbeatCounts(t *testing.T, logs *logLines, name string) []map[string]int64 {
	t.Helper()
	logs.mu.Lock()
	defer logs.mu.Unlock()
	var out []map[string]int64
	for _, l := range logs.lines {
		if !strings.HasPrefix(l, heartbeatsTotalPrefix) {
			continue
		}
		var counts map[string]int64
		if err := json.Unmarshal([]byte(logFields(l)[name]), &counts); err != nil {
			t.Fatalf("%q: %v", l, err)
		}
		out = append(out, counts)
	}
	return out
}

// ownerKind is an answer of an owner, with how its heartbeat ends.
type ownerKind struct {
	answer    func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer
	end, diff string
	// How many come in the first minute and in the second.
	times [2]int
}

// ownerKinds are answers of every kind to a vector's heartbeat: as the rules have
// it, not as they have it, and with no verdict.
func ownerKinds(t *testing.T, vec hbVerdictCase) []ownerKind {
	t.Helper()
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	taken := func(before int64) func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
		return func(hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
			return frontdoor.HeartbeatAnswer{
				Status:   frontdoor.Accepted,
				Deadline: deadline,
				Hold:     &frontdoor.HeartbeatHold{Before: before, Counts: hb.Counts.Clone(), Endpoint: hb.Endpoint},
			}
		}
	}
	says := func(ans frontdoor.HeartbeatAnswer) func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
		return func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer { return ans }
	}
	return []ownerKind{
		{taken(0), "answered.accepted", "", [2]int{4, 1}},
		{taken(1), "answered.replay", "", [2]int{1, 2}},
		{says(frontdoor.HeartbeatAnswer{
			Status: frontdoor.Stale, Hold: &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
		}), "answered.owner_stale_seq", "", [2]int{2, 0}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: deadline}), "asked.accepted", "owner_accepted", [2]int{3, 0}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Stale}), "asked.stale", "owner_stale", [2]int{2, 1}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected}), "asked.rejected", "owner_rejected", [2]int{1, 3}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Invalid}), "asked.invalid", "owner_invalid", [2]int{4, 2}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Retry}), "asked.retry", "", [2]int{2, 1}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Decided}), "asked.decided", "", [2]int{1, 1}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.DeadlinePassed}), "asked.deadline_passed", "", [2]int{3, 0}},
		{says(frontdoor.HeartbeatAnswer{}), "asked.unknown", "", [2]int{1, 1}},
		{says(frontdoor.HeartbeatAnswer{Status: frontdoor.Busy}), "asked.unknown", "", [2]int{2, 0}},
	}
}

// TestAMinuteCountsEveryAnswerOfOwners sends heartbeats whose owners answer in
// turn as the rules have it, not as they have it, and with no verdict: each is
// counted in its own minute as often as it came, whatever came between, and the
// totals go on over the minutes.
func TestAMinuteCountsEveryAnswerOfOwners(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	kinds := ownerKinds(t, vec)

	bubble.Test(t, func(t *testing.T) {
		var next func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer
		h := newHeartbeatHarness(t, hbOpts{
			answerWorkspaces: []string{baseRow.WorkspaceID},
			admitter: &hbFakeAdmitter{fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
				return next(hb)
			}},
		})
		h.rows.by[baseRow.AuthorizationID] = baseRow
		h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(pythonAcceptBody(1, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())))
		})

		totals := map[string]int64{}
		var wantLines []CountsLine
		var wantTotals []map[string]int64
		wantDetails := 0
		for minute := range 2 {
			line := CountsLine{
				Counts: map[string]int64{"arrived": 0, "answered": 0},
				ByName: map[string]map[string]int64{"ends": {}, "diffs": {}, "reasons": {}},
			}
			// One of each kind in turn, until none is left of any.
			for round, sent := 0, true; sent; round++ {
				sent = false
				for _, kind := range kinds {
					if round >= kind.times[minute] {
						continue
					}
					sent, next = true, kind.answer
					h.sendSigned(vec.RequestBody)
					if ev := h.waitEnd(); ev.end != kind.end || ev.diffClass != kind.diff {
						t.Fatalf("ended as %q, %q; want %q, %q", ev.end, ev.diffClass, kind.end, kind.diff)
					}
					head, reason, _ := strings.Cut(kind.end, ".")
					line.Counts["arrived"]++
					line.ByName["ends"][head]++
					line.ByName["reasons"][reason]++
					if head == "answered" {
						line.Counts["answered"]++
					}
					if kind.diff != "" {
						line.ByName["diffs"][kind.diff]++
						wantDetails++
					}
					totals["arrived"]++
					totals[kind.end]++
				}
			}
			wantLines = append(wantLines, line)
			wantTotals = append(wantTotals, maps.Clone(totals))
			if minute == 0 {
				h.edge.heartbeats.flush(false)
			}
		}
		h.edge.WaitHeartbeats(context.Background())

		lines := parsedLines(t, h.logs)
		if len(lines) != len(wantLines) {
			t.Fatalf("minutes = %+v", lines)
		}
		for i, want := range wantLines {
			got := lines[i]
			for _, name := range []string{"arrived", "answered"} {
				if got.Counts[name] != want.Counts[name] {
					t.Fatalf("minute %d: %s = %d, want %d", i, name, got.Counts[name], want.Counts[name])
				}
			}
			for name, counts := range want.ByName {
				if !maps.Equal(got.ByName[name], counts) {
					t.Fatalf("minute %d: %s = %v, want %v", i, name, got.ByName[name], counts)
				}
			}
		}
		if got := heartbeatTotals(t, h.logs); !slices.EqualFunc(got, wantTotals, maps.Equal) {
			t.Fatalf("totals = %v, want %v", got, wantTotals)
		}
		if got := len(h.diffLines()); got != wantDetails {
			t.Fatalf("%d lines of what owners said not as the rules have it, want %d", got, wantDetails)
		}
	})
}

// TestAHeartbeatIsCountedWholeInTheMinuteThatItEndsIn: minutes pass while its
// owner and while Python have it, and have only that it arrived. Its end, its
// reason and its difference come together, in the last.
func TestAHeartbeatIsCountedWholeInTheMinuteThatItEndsIn(t *testing.T) {
	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	for _, kind := range ownerKinds(t, vec) {
		bubble.Test(t, func(t *testing.T) {
			var h *hbHarness
			h = newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter: &hbFakeAdmitter{fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					h.edge.heartbeats.flush(false)
					return kind.answer(hb)
				}},
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				h.edge.heartbeats.flush(false)
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(pythonAcceptBody(1, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())))
			})
			h.sendSigned(vec.RequestBody)
			h.waitEnd()
			h.edge.WaitHeartbeats(context.Background())

			head, reason, _ := strings.Cut(kind.end, ".")
			empty := func() map[string]map[string]int64 {
				return map[string]map[string]int64{"ends": {}, "diffs": {}, "reasons": {}}
			}
			want := []CountsLine{{Counts: map[string]int64{"arrived": 1, "answered": 0}, ByName: empty()}}
			last := CountsLine{Counts: map[string]int64{"arrived": 0, "answered": 0}, ByName: empty()}
			if head == "answered" {
				last.Counts["answered"] = 1
			} else { // a minute passed while Python had it
				want = append(want, CountsLine{Counts: map[string]int64{"arrived": 0, "answered": 0}, ByName: empty()})
			}
			last.ByName["ends"][head], last.ByName["reasons"][reason] = 1, 1
			if kind.diff != "" {
				last.ByName["diffs"][kind.diff] = 1
			}
			want = append(want, last)
			totals, lines := heartbeatTotals(t, h.logs), parsedLines(t, h.logs)
			if len(lines) != len(want) || len(totals) != len(want) {
				t.Fatalf("%s: %d minutes and %d totals, want %d of each", kind.end, len(lines), len(totals), len(want))
			}
			for i, got := range lines {
				wantTotals := map[string]int64{"arrived": 1}
				if i == len(want)-1 {
					wantTotals[kind.end] = 1
				}
				if !maps.Equal(totals[i], wantTotals) || !maps.Equal(got.Counts, want[i].Counts) || !maps.EqualFunc(got.ByName, want[i].ByName, maps.Equal) {
					t.Fatalf("%s: minute %d of %d is %+v, totals %v", kind.end, i, len(want), got, totals)
				}
			}
		})
	}
}

// checkedGo is a package's own files, read and checked as Go for what its
// string constants are worth, however they are written.
type checkedGo struct {
	files map[string]*ast.File
	pkg   *types.Package
	info  *types.Info
	// Which argument of a function is a heartbeat's end, and which result.
	takesEnd, givesEnd map[types.Object]int
	// The function that a variable or a field is another name for, if it is one's alone.
	standsFor map[types.Object]types.Object
}

// goModule reads this module's packages, each once, for the ones that import
// them. What comes of other modules has no known type, which no constant here
// needs.
type goModule struct {
	t    *testing.T
	read map[string]*types.Package
}

func (m goModule) Import(path string) (*types.Package, error) {
	inner, ok := strings.CutPrefix(path, "github.com/Lore-Hex/quill-router/fastpath/")
	if !ok {
		return nil, errors.New("not read")
	}
	if m.read[path] == nil {
		m.read[path] = checkGo(m.t, filepath.Join("..", "..", filepath.FromSlash(inner)), m).pkg
	}
	return m.read[path], nil
}

// checkGo reads the package of a folder.
func checkGo(t *testing.T, dir string, from goModule) checkedGo {
	t.Helper()
	paths, err := filepath.Glob(filepath.Join(dir, "*.go"))
	if err != nil {
		t.Fatal(err)
	}
	fset := gotoken.NewFileSet()
	got := checkedGo{files: map[string]*ast.File{}, info: &types.Info{
		Types: map[ast.Expr]types.TypeAndValue{}, Defs: map[*ast.Ident]types.Object{}, Uses: map[*ast.Ident]types.Object{},
	}}
	var files []*ast.File
	for _, path := range paths {
		if strings.HasSuffix(path, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		got.files[filepath.Base(path)] = file
		files = append(files, file)
	}
	conf := types.Config{Importer: from, Error: func(error) {}}
	got.pkg, _ = conf.Check(dir, fset, files, got.info)
	if got.pkg == nil {
		t.Fatalf("%s is no package", dir)
	}
	got.standsFor = map[types.Object]types.Object{}
	got.inspect(func(n ast.Node) bool {
		got.gave(n, func(name ast.Expr, value ast.Expr, _ int) {
			of := got.named(name)
			if of == nil || value == nil {
				return
			}
			if _, isFunc := of.Type().Underlying().(*types.Signature); !isFunc {
				return
			}
			// What has two, or one that has no name, stands for none.
			it := got.named(value)
			if was, ok := got.standsFor[of]; ok && was != it {
				it = nil
			}
			got.standsFor[of] = it
		})
		return true
	})
	return got
}

// gave tells of each name that a statement, a declaration or a struct gives a
// value: with the value, and which of its results it is.
func (c checkedGo) gave(n ast.Node, tell func(name, value ast.Expr, result int)) {
	several := func(names, values []ast.Expr) {
		for i, name := range names {
			switch len(values) {
			case len(names):
				tell(name, values[i], 0)
			case 1:
				tell(name, values[0], i)
			}
		}
	}
	switch x := n.(type) {
	case *ast.AssignStmt:
		several(x.Lhs, x.Rhs)
	case *ast.ValueSpec:
		names := make([]ast.Expr, len(x.Names))
		for i, name := range x.Names {
			names[i] = name
		}
		several(names, x.Values)
	case *ast.KeyValueExpr:
		if field, ok := x.Key.(*ast.Ident); ok {
			tell(field, x.Value, 0)
		}
	}
}

// named gives what a name, or a field or method of something, is of.
func (c checkedGo) named(expr ast.Expr) types.Object {
	switch x := ast.Unparen(expr).(type) {
	case *ast.SelectorExpr:
		return c.info.ObjectOf(x.Sel)
	case *ast.Ident:
		return c.info.ObjectOf(x)
	}
	return nil
}

// inspect goes through every file of the package, in one order.
func (c checkedGo) inspect(each func(ast.Node) bool) {
	for _, name := range sortedKeys(c.files) {
		ast.Inspect(c.files[name], each)
	}
}

// reached gives a function of the package, by the name that the runtime has for
// it, and every one that is called from there on.
func (c checkedGo) reached(t *testing.T, first any) []*ast.FuncDecl {
	t.Helper()
	declared := map[types.Object]*ast.FuncDecl{}
	c.inspect(func(n ast.Node) bool {
		if fn, ok := n.(*ast.FuncDecl); ok && fn.Body != nil {
			declared[c.info.Defs[fn.Name]] = fn
		}
		return true
	})
	var out []*ast.FuncDecl
	seen := map[types.Object]bool{}
	var from func(of types.Object)
	from = func(of types.Object) {
		fn := declared[of]
		if fn == nil || seen[of] {
			return
		}
		seen[of] = true
		out = append(out, fn)
		ast.Inspect(fn.Body, func(n ast.Node) bool {
			if call, ok := n.(*ast.CallExpr); ok {
				from(c.called(call))
			}
			return true
		})
	}
	name := runtime.FuncForPC(reflect.ValueOf(first).Pointer()).Name()
	for of := range declared {
		if strings.HasSuffix(name, "."+strings.ReplaceAll(of.(*types.Func).FullName(), c.pkg.Path()+".", "")) {
			from(of)
		}
	}
	if len(out) == 0 {
		t.Fatalf("%s is not declared here", name)
	}
	return out
}

// text gives what a string expression is worth, if that is known before it runs.
func (c checkedGo) text(expr ast.Expr) (string, bool) {
	value := c.info.Types[expr].Value
	if value == nil || value.Kind() != constant.String {
		return "", false
	}
	return constant.StringVal(value), true
}

// followEnds fills in takesEnd and givesEnd: back from the hook that tells this
// file's tests of each heartbeat's end, whose fourth argument it is, over every
// function that passes on a parameter of its own or what another one gave it.
func (c *checkedGo) followEnds(t *testing.T) {
	t.Helper()
	const hooksEnd = 3
	var hook types.Object
	of := c.pkg.Scope().Lookup("heartbeats").Type().Underlying().(*types.Struct)
	for i := range of.NumFields() {
		if of.Field(i).Name() == "ended" {
			hook = of.Field(i)
		}
	}
	c.takesEnd, c.givesEnd = map[types.Object]int{hook: hooksEnd}, map[types.Object]int{}
	set := func(places map[types.Object]int, of types.Object, at int) bool {
		if was, ok := places[of]; ok && was != at {
			t.Fatalf("%s has an end in two places, %d and %d", of.Name(), was, at)
		} else if ok {
			return false
		}
		places[of] = at
		return true
	}
	for more := true; more; {
		more = false
		c.functions(func(of types.Object, typ *ast.FuncType, body *ast.BlockStmt) {
			params := map[types.Object]int{}
			for _, field := range typ.Params.List {
				for _, name := range field.Names {
					params[c.info.Defs[name]] = len(params)
				}
			}
			ends := map[types.Object]bool{}
			ast.Inspect(body, func(n ast.Node) bool {
				if call, ok := n.(*ast.CallExpr); ok {
					switch end := ast.Unparen(c.endOf(call)).(type) {
					case *ast.Ident:
						ends[c.info.ObjectOf(end)] = true
					case *ast.CallExpr:
						if of := c.called(end); of != nil && !c.info.Types[end.Fun].IsType() {
							more = set(c.givesEnd, of, 0) || more
						}
					}
				}
				return true
			})
			for one := range ends {
				if at, ok := params[one]; ok {
					more = set(c.takesEnd, of, at) || more
				}
			}
			ast.Inspect(body, func(n ast.Node) bool {
				c.gave(n, func(name, value ast.Expr, i int) {
					call, called := ast.Unparen(value).(*ast.CallExpr)
					if called && c.called(call) != nil && ends[c.named(name)] {
						more = set(c.givesEnd, c.called(call), i) || more
					}
				})
				return true
			})
		})
	}
}

// functions tells of each function of the package that has a name: a declared
// one, and one that is given to a variable or a field.
func (c checkedGo) functions(tell func(of types.Object, typ *ast.FuncType, body *ast.BlockStmt)) {
	c.inspect(func(n ast.Node) bool {
		if fn, ok := n.(*ast.FuncDecl); ok && fn.Body != nil {
			tell(c.info.Defs[fn.Name], fn.Type, fn.Body)
		}
		c.gave(n, func(name, value ast.Expr, _ int) {
			if fn, ok := ast.Unparen(value).(*ast.FuncLit); ok && c.named(name) != nil {
				tell(c.named(name), fn.Type, fn.Body)
			}
		})
		return true
	})
}

// called gives the function, method or field that is called, if it has a name:
// its own, where it is called by another.
func (c checkedGo) called(call *ast.CallExpr) types.Object {
	of := c.named(call.Fun)
	for range len(c.standsFor) {
		_, takes := c.takesEnd[of]
		it := c.standsFor[of]
		if takes || it == nil {
			break
		}
		of = it
	}
	return of
}

// endOf gives the argument of a call that is a heartbeat's end, or nil.
func (c checkedGo) endOf(call *ast.CallExpr) ast.Expr {
	at, ok := c.takesEnd[c.called(call)]
	if !ok || at >= len(call.Args) {
		return nil
	}
	return call.Args[at]
}

// word is what a string expression can be worth: its text, whole, or what it
// begins with and whose words come after that.
type word struct{ text, then string }

// givenElsewhere is what a parameter of takesEnd has, whose values are its
// callers', and what a function of givesEnd returned: both are read there.
const givenElsewhere = "given elsewhere"

// words gives everything that a string expression can be worth: of a sum each
// way to put its parts together, and of a variable each value that the package
// gives it. What is known only as it runs is named by where it comes from: a
// type of words of its own, or a struct's field. A word that is made in another
// way is an error, so that none is missed.
func (c checkedGo) words(t *testing.T, expr ast.Expr) []word {
	t.Helper()
	open := map[types.Object]bool{}
	named := func(of ast.Expr) string {
		typ := c.info.Types[of].Type
		if pointer, ok := typ.(*types.Pointer); ok {
			typ = pointer.Elem()
		}
		if name, ok := typ.(*types.Named); ok {
			return name.Obj().Name()
		}
		return ""
	}
	var from func(ast.Expr) []word
	variable := func(id *ast.Ident) []word {
		of := c.info.ObjectOf(id)
		if open[of] {
			t.Errorf("%s is made of itself, which is not read here", id.Name)
			return nil
		}
		open[of] = true
		defer delete(open, of)
		is := func(name ast.Node) bool {
			id, ok := name.(*ast.Ident)
			return ok && c.info.ObjectOf(id) == of
		}
		var out []word
		c.functions(func(of types.Object, typ *ast.FuncType, _ *ast.BlockStmt) {
			i := 0
			for _, field := range typ.Params.List {
				for _, name := range field.Names {
					if at, ok := c.takesEnd[of]; ok && at == i && is(name) {
						out = append(out, word{then: givenElsewhere})
					}
					i++
				}
			}
		})
		c.inspect(func(n ast.Node) bool {
			many := false
			switch x := n.(type) {
			case *ast.AssignStmt:
				many = len(x.Lhs) != len(x.Rhs)
				if x.Tok != gotoken.ASSIGN && x.Tok != gotoken.DEFINE && slices.ContainsFunc(x.Lhs, func(name ast.Expr) bool { return is(name) }) {
					t.Errorf("%s is changed by %s, which is not read here", id.Name, x.Tok)
					return true
				}
			case *ast.ValueSpec:
				many = len(x.Names) != len(x.Values)
			}
			c.gave(n, func(name, value ast.Expr, i int) {
				if !is(name) {
					return
				}
				call, called := ast.Unparen(value).(*ast.CallExpr)
				switch {
				case called && c.gives(call, i):
					out = append(out, word{then: givenElsewhere})
				case !many:
					out = append(out, from(value)...)
				case named(id) != "":
					out = append(out, word{then: named(id)})
				default:
					t.Errorf("%s is one of several values that are not read here", id.Name)
				}
			})
			switch x := n.(type) {
			case *ast.RangeStmt:
				if x.Key != nil && is(x.Key) || x.Value != nil && is(x.Value) {
					t.Errorf("%s is one of a range, which is not read here", id.Name)
				}
			case *ast.UnaryExpr:
				if x.Op == gotoken.AND && is(ast.Unparen(x.X)) {
					t.Errorf("%s can be changed through its address, which is not read here", id.Name)
				}
			}
			return true
		})
		if len(out) == 0 {
			t.Errorf("no value of %s is read here", id.Name)
		}
		return out
	}
	from = func(expr ast.Expr) []word {
		expr = ast.Unparen(expr)
		if text, ok := c.text(expr); ok {
			return []word{{text: text}}
		}
		switch x := expr.(type) {
		case *ast.BinaryExpr:
			var out []word
			for _, first := range from(x.X) {
				if first.then != "" {
					t.Errorf("a word goes on after its %s, which is not read here", first.then)
				}
				for _, last := range from(x.Y) {
					out = append(out, word{first.text + last.text, last.then})
				}
			}
			return out
		case *ast.Ident:
			return variable(x)
		case *ast.SelectorExpr:
			if of := named(x); of != "" {
				return []word{{then: of}}
			}
			if of := named(x.X); of != "" {
				return []word{{then: of + "." + x.Sel.Name}}
			}
		case *ast.CallExpr:
			if c.info.Types[x.Fun].IsType() && len(x.Args) == 1 {
				return from(x.Args[0])
			}
			if c.gives(x, 0) {
				return []word{{then: givenElsewhere}}
			}
		}
		t.Errorf("an end's word is made in a way that is not read here: %T", expr)
		return nil
	}
	return from(expr)
}

// madeBeforeEachBareReturn refuses a bare return that some way through fn comes
// to with nothing yet given to its named result, which is then empty.
func (c checkedGo) madeBeforeEachBareReturn(t *testing.T, fn *ast.FuncDecl, result *ast.Ident) {
	t.Helper()
	// Each gives whether the result is made at its end, or its end is not come to.
	var all func(list []ast.Stmt, made bool) bool
	var one func(stmt ast.Stmt, made bool) bool
	clauses := func(body *ast.BlockStmt, made, always bool) bool {
		each := true
		for _, clause := range body.List {
			switch x := clause.(type) {
			case *ast.CaseClause:
				always = always || x.List == nil
				each = all(x.Body, made) && each
			case *ast.CommClause:
				each = all(x.Body, made) && each
			}
		}
		return made || always && each
	}
	one = func(stmt ast.Stmt, made bool) bool {
		switch x := stmt.(type) {
		case *ast.AssignStmt:
			return made || slices.ContainsFunc(x.Lhs, func(name ast.Expr) bool {
				id, ok := name.(*ast.Ident)
				return ok && c.info.ObjectOf(id) == c.info.ObjectOf(result)
			})
		case *ast.ReturnStmt:
			if len(x.Results) == 0 && !made {
				t.Errorf("a bare return comes before anything is given to %s", result.Name)
			}
			return true
		case *ast.BlockStmt:
			return all(x.List, made)
		case *ast.LabeledStmt:
			return one(x.Stmt, made)
		case *ast.IfStmt:
			then, otherwise := all(x.Body.List, made), made
			if x.Else != nil {
				otherwise = one(x.Else, made)
			}
			return then && otherwise
		case *ast.SwitchStmt:
			return clauses(x.Body, made, false)
		case *ast.TypeSwitchStmt:
			return clauses(x.Body, made, false)
		case *ast.SelectStmt:
			return clauses(x.Body, made, true)
		case *ast.ForStmt:
			all(x.Body.List, made)
		case *ast.RangeStmt:
			all(x.Body.List, made)
		}
		return made
	}
	all = func(list []ast.Stmt, made bool) bool {
		for _, stmt := range list {
			made = one(stmt, made)
		}
		return made
	}
	all(fn.Body.List, false)
}

// gives says whether the result of a call that is at i is a heartbeat's end.
func (c checkedGo) gives(call *ast.CallExpr, i int) bool {
	at, ok := c.givesEnd[c.called(call)]
	return ok && at == i
}

// strings gives the package's string constants whose names begin so, by name;
// of the named type alone, if one is given.
func (c checkedGo) strings(t *testing.T, prefix, ofType string) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, name := range c.pkg.Scope().Names() {
		one, ok := c.pkg.Scope().Lookup(name).(*types.Const)
		if !ok || !strings.HasPrefix(name, prefix) {
			continue
		}
		if named, ok := one.Type().(*types.Named); ofType != "" && (!ok || named.Obj().Name() != ofType) {
			continue
		}
		if one.Val().Kind() != constant.String {
			if prefix == "" {
				continue
			}
			t.Fatalf("%s is no text", name)
		}
		out[name] = constant.StringVal(one.Val())
	}
	if len(out) == 0 {
		t.Fatalf("no constant begins with %s", prefix)
	}
	return out
}

type edgeHeartbeatWordsFile struct {
	Asked            []string          `json:"asked"`
	HeldBack         []string          `json:"held_back"`
	NotTheRules      []string          `json:"not_the_rules"`
	OwnerDiffClasses map[string]string `json:"owner_diff_classes"`
	OwnerDiffLine    string            `json:"owner_diff_line"`
	Served           []string          `json:"served"`
	Totals           []string          `json:"totals"`
}

// heartbeatWords reads the words that Go and Python share.
func heartbeatWords(t *testing.T) edgeHeartbeatWordsFile {
	t.Helper()
	words, err := readHeartbeatWords()
	if err != nil {
		t.Fatal(err)
	}
	return words
}

var readHeartbeatWords = sync.OnceValues(func() (words edgeHeartbeatWordsFile, err error) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_heartbeat_words_v1.json"))
	if err == nil {
		err = json.Unmarshal(raw, &words)
	}
	return words, err
})

func sortedKeys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}

// TestEdgeHeartbeatVocabularyAndHeldBack holds fastpath/testdata/edge_heartbeat_words_v1.json
// to the real Go edge code: running real requests for every frontdoor heartbeat
// status (plus the empty fallback) and every held-back eligibility branch, and
// inspecting the Go AST (not line patterns) so line wrapping never breaks it.
func TestEdgeHeartbeatVocabularyAndHeldBack(t *testing.T) {
	want := heartbeatWords(t)

	vec := heartbeatVectorNamed(t, "accept_under_cap_unclamped")
	baseRow := vec.Row.toSettleRow(t)
	deadline, err := time.Parse(time.RFC3339Nano, vec.OwnerDeadline)
	if err != nil {
		t.Fatal(err)
	}
	seq2Body := hbRewriteRequestField(t, vec.RequestBody, "seq", int64(2))
	pySeq1 := pythonAcceptBody(1, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())
	pySeq2 := pythonAcceptBody(2, vec.Expect.CapMicro, vec.Expect.RunningMicro.String())

	// 1. Run every status that a front door has, and two that none has, through
	// the real answering handler to collect asked, not_the_rules,
	// owner_diff_classes, and served directly from execution.
	t.Run("runtime_asked_served_and_owner_diffs", func(t *testing.T) {
		gotAsked := map[string]bool{}
		gotNotTheRules := map[string]bool{}
		gotDiffClasses := map[string]string{}
		gotServed := map[string]bool{}

		// One heartbeat: its end, and the lines of owners' answers that are not
		// as the rules have them. Each of those, and no other, is in the minute's
		// diffs, which page.
		runOne := func(body, pyResp string, fn func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer) (hbEndEvent, []string) {
			var (
				ev    hbEndEvent
				diffs []string
			)
			bubble.Test(t, func(t *testing.T) {
				adm := &hbFakeAdmitter{
					fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return fn(hb)
					},
				}
				h := newHeartbeatHarness(t, hbOpts{
					answerWorkspaces: []string{baseRow.WorkspaceID},
					admitter:         adm,
				})
				h.rows.by[baseRow.AuthorizationID] = baseRow
				h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(pyResp))
				})
				h.sendSigned(body)
				ev = h.waitEnd()
				h.edge.WaitHeartbeats(context.Background())
				diffs = h.diffLines()
				counted := map[string]int64{}
				if ev.diffClass != "" {
					counted[ev.diffClass] = 1
				}
				lines := parsedLines(t, h.logs)
				if len(lines) != 1 || !maps.Equal(lines[0].ByName["diffs"], counted) {
					t.Fatalf("minute = %+v, want diffs %v", lines, counted)
				}
				// And the word that the reader adds up is the one it ended as.
				totals := heartbeatTotals(t, h.logs)
				if want := map[string]int64{"arrived": 1, ev.end: 1}; len(totals) != 1 || !maps.Equal(totals[0], want) {
					t.Fatalf("totals = %v, want %v", totals, want)
				}
			})
			return ev, diffs
		}

		// The line that it writes of an answer that is not as the rules have it,
		// whole: tests/test_fastpath_comparison_day.py gives the reader the same.
		isTheLine := func(st frontdoor.Status, seq int, got []string) bool {
			line := strings.NewReplacer("AUTHORIZATION", baseRow.AuthorizationID, "SEQ", strconv.Itoa(seq),
				"STATUS", string(st)).Replace(want.OwnerDiffLine)
			return slices.Equal(got, []string{"<3>" + line})
		}
		endsAs := func(ev hbEndEvent, end, diffClass string) {
			t.Helper()
			if ev.end != end || ev.diffClass != diffClass {
				t.Fatalf("end %q, diff %q; want %q, %q", ev.end, ev.diffClass, end, diffClass)
			}
		}
		// The list is of a heartbeat's answers. Each other of a front door's, now or
		// to come, has the one word that the readers have for it.
		statuses := []frontdoor.Status{"", "new"}
		for _, st := range checkGo(t, filepath.Join("..", "frontdoor"), goModule{t: t, read: map[string]*types.Package{}}).strings(t, "", "Status") {
			statuses = append(statuses, frontdoor.Status(st))
		}
		for _, st := range frontdoor.HeartbeatStatuses {
			if !slices.Contains(statuses, st) {
				t.Fatalf("%q is no status of a front door's", st)
			}
		}
		for _, st := range statuses {
			asked, notTheRules := "asked."+string(st), "owner_"+string(st)
			if !slices.Contains(frontdoor.HeartbeatStatuses, st) {
				asked = "asked.unknown"
			}
			switch st {
			case frontdoor.Accepted:
				evFresh, dFresh := runOne(vec.RequestBody, pySeq1, func(hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{
						Status:   frontdoor.Accepted,
						Deadline: deadline,
						Hold:     &frontdoor.HeartbeatHold{Before: 0, Counts: hb.Counts.Clone(), Endpoint: hb.Endpoint},
					}
				})
				if len(dFresh) != 0 {
					t.Fatalf("fresh accept wrote %v", dFresh)
				}
				endsAs(evFresh, "answered.accepted", "")
				gotServed[evFresh.end] = true

				evReplay, dReplay := runOne(vec.RequestBody, pySeq1, func(hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{
						Status:   frontdoor.Accepted,
						Deadline: deadline,
						Hold:     &frontdoor.HeartbeatHold{Before: 1, Counts: hb.Counts.Clone(), Endpoint: hb.Endpoint},
					}
				})
				if len(dReplay) != 0 {
					t.Fatalf("replay accept wrote %v", dReplay)
				}
				endsAs(evReplay, "answered.replay", "")
				gotServed[evReplay.end] = true

				evBad, dBad := runOne(vec.RequestBody, pySeq1, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Accepted, Deadline: deadline}
				})
				if !isTheLine(frontdoor.Accepted, 1, dBad) {
					t.Fatalf("inconsistent accepted: diffs=%q ev=%+v", dBad, evBad)
				}
				endsAs(evBad, asked, notTheRules)
				gotAsked[evBad.end] = true
				gotNotTheRules[evBad.end] = true
				gotDiffClasses[evBad.end] = evBad.diffClass

			case frontdoor.Stale:
				evGood, dGood := runOne(vec.RequestBody, pySeq1, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{
						Status: frontdoor.Stale,
						Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: ownerRuleStaleSeq},
					}
				})
				if len(dGood) != 0 {
					t.Fatalf("valid stale wrote %v", dGood)
				}
				endsAs(evGood, "answered.owner_"+ownerRuleStaleSeq, "")
				gotServed[evGood.end] = true

				evBad, dBad := runOne(vec.RequestBody, pySeq1, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Stale}
				})
				if !isTheLine(frontdoor.Stale, 1, dBad) {
					t.Fatalf("inconsistent stale: diffs=%q ev=%+v", dBad, evBad)
				}
				endsAs(evBad, asked, notTheRules)
				gotAsked[evBad.end] = true
				gotNotTheRules[evBad.end] = true
				gotDiffClasses[evBad.end] = evBad.diffClass

			case frontdoor.Rejected:
				for _, rule := range []string{ownerRuleEndpointMismatch, ownerRuleUsageRegression} {
					evGood, dGood := runOne(seq2Body, pySeq2, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
						return frontdoor.HeartbeatAnswer{
							Status: frontdoor.Rejected,
							Hold:   &frontdoor.HeartbeatHold{Before: 1, Rule: rule},
						}
					})
					if len(dGood) != 0 {
						t.Fatalf("valid rejected (%s) wrote %v", rule, dGood)
					}
					endsAs(evGood, "answered.owner_"+rule, "")
					gotServed[evGood.end] = true
				}
				evBad, dBad := runOne(seq2Body, pySeq2, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Rejected}
				})
				if !isTheLine(frontdoor.Rejected, 2, dBad) {
					t.Fatalf("inconsistent rejected: diffs=%q ev=%+v", dBad, evBad)
				}
				endsAs(evBad, asked, notTheRules)
				gotAsked[evBad.end] = true
				gotNotTheRules[evBad.end] = true
				gotDiffClasses[evBad.end] = evBad.diffClass

			case frontdoor.Invalid:
				evBad, dBad := runOne(vec.RequestBody, pySeq1, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: frontdoor.Invalid}
				})
				if !isTheLine(frontdoor.Invalid, 1, dBad) {
					t.Fatalf("invalid: diffs=%q ev=%+v", dBad, evBad)
				}
				endsAs(evBad, asked, notTheRules)
				gotAsked[evBad.end] = true
				gotNotTheRules[evBad.end] = true
				gotDiffClasses[evBad.end] = evBad.diffClass

			default:
				evPass, dPass := runOne(vec.RequestBody, pySeq1, func(frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					return frontdoor.HeartbeatAnswer{Status: st}
				})
				if len(dPass) != 0 {
					t.Fatalf("status %q wrote %v, ev=%+v", st, dPass, evPass)
				}
				endsAs(evPass, asked, "")
				gotAsked[evPass.end] = true
			}
		}

		if got := sortedKeys(gotAsked); !slices.Equal(got, want.Asked) {
			t.Fatalf("asked = %v, want %v", got, want.Asked)
		}
		if got := sortedKeys(gotNotTheRules); !slices.Equal(got, want.NotTheRules) {
			t.Fatalf("not_the_rules = %v, want %v", got, want.NotTheRules)
		}
		if !maps.Equal(gotDiffClasses, want.OwnerDiffClasses) {
			t.Fatalf("owner_diff_classes = %v, want %v", gotDiffClasses, want.OwnerDiffClasses)
		}
		if got := sortedKeys(gotServed); !slices.Equal(got, want.Served) {
			t.Fatalf("served = %v, want %v", got, want.Served)
		}
	})

	// An owner's refusal is answered if it is by one of these rules, and by no
	// other: each text that the edge's code names is tried, and what an owner, a
	// front door or the edge's own verdict calls something else.
	ownersRules := map[frontdoor.Status][]string{
		frontdoor.Accepted: {""},
		frontdoor.Stale:    {"stale_seq"},
		frontdoor.Rejected: {"endpoint_mismatch", "usage_regression"},
	}
	t.Run("runtime_rules_of_an_owner", func(t *testing.T) {
		module := goModule{t: t, read: map[string]*types.Package{}}
		words := map[string]bool{"": true, "new": true}
		for _, dir := range []string{".", "../owner", "../frontdoor", "../edgeheartbeat"} {
			of := checkGo(t, filepath.FromSlash(dir), module)
			of.inspect(func(n ast.Node) bool {
				if expr, ok := n.(ast.Expr); ok {
					if text, known := of.text(expr); known {
						words[text] = true
					}
				}
				return true
			})
		}
		for _, rules := range ownersRules {
			for _, rule := range rules {
				if !words[rule] {
					t.Fatalf("%q is named nowhere", rule)
				}
				// Nor by one that only begins, or ends, or is written nearly so.
				for _, near := range []string{rule + "_2", "not_" + rule, strings.ToUpper(rule), " " + rule, rule[:len(rule)/2]} {
					words[near] = true
				}
			}
		}
		bubble.Test(t, func(t *testing.T) {
			var ans frontdoor.HeartbeatAnswer
			h := newHeartbeatHarness(t, hbOpts{
				answerWorkspaces: []string{baseRow.WorkspaceID},
				admitter: &hbFakeAdmitter{fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
					if ans.Status == frontdoor.Accepted {
						ans.Hold.Counts, ans.Hold.Endpoint = hb.Counts.Clone(), hb.Endpoint
					}
					return ans
				}},
				logDiff: func(string) {},
			})
			h.rows.by[baseRow.AuthorizationID] = baseRow
			for status, rules := range ownersRules {
				var answered []string
				for _, rule := range sortedKeys(words) {
					ans = frontdoor.HeartbeatAnswer{Status: status, Deadline: deadline, Hold: &frontdoor.HeartbeatHold{Before: 1, Rule: rule}}
					as := "answered.owner_" + rule
					switch status {
					case frontdoor.Accepted:
						as = "answered.accepted"
					case frontdoor.Stale:
						ans.Hold.Before = 2
					}
					h.sendSigned(seq2Body)
					switch end := h.waitEnd().end; end {
					case as:
						answered = append(answered, rule)
					case "asked." + string(status):
					default:
						t.Fatalf("%s by the rule %q ended as %q", status, rule, end)
					}
				}
				if !slices.Equal(answered, rules) {
					t.Errorf("%s is answered by the rules %q, want %q alone", status, answered, rules)
				}
			}
		})
	})

	// A process that has had every end there is counts each of them by its name,
	// also of those held back: the readers know no word for the rest.
	t.Run("runtime_all_ends_in_one_process", func(t *testing.T) {
		ends := slices.DeleteFunc(slices.Clone(want.Totals), func(word string) bool { return word == "arrived" })
		for _, last := range []func([]string){func([]string) {}, slices.Reverse[[]string]} {
			last(ends)
			bubble.Test(t, func(t *testing.T) {
				h := newHeartbeatHarness(t, hbOpts{})
				counted := map[string]int64{}
				for range 2 {
					for i, end := range ends {
						for range i + 1 {
							class := want.OwnerDiffClasses[end]
							if end == "differs" {
								class = hbDiffAnswerBody
							}
							req := h.edge.heartbeats.beginRequest()
							req.heldBack = slices.Contains(want.HeldBack, end)
							req.finish("-", 0, end, class)
							h.edge.heartbeats.inflight.Done()
							h.waitEnd()
							counted["arrived"]++
							counted[end]++
						}
					}
				}
				h.edge.WaitHeartbeats(context.Background())
				held := map[string]int64{}
				for _, end := range want.HeldBack {
					held[end] = counted[end]
				}
				if totals := heartbeatTotals(t, h.logs); len(totals) != 1 || !maps.Equal(totals[0], counted) {
					t.Errorf("totals = %v, want %v", totals, counted)
				}
				if got := heartbeatCounts(t, h.logs, "held_back"); len(got) != 1 || !maps.Equal(got[0], held) {
					t.Errorf("held back = %v, want %v", got, held)
				}
				diffs := map[string]int64{hbDiffAnswerBody: counted["differs"]}
				for end, class := range want.OwnerDiffClasses {
					diffs[class] = counted[end]
				}
				if lines := parsedLines(t, h.logs); len(lines) != 1 || !maps.Equal(lines[0].ByName["diffs"], diffs) {
					t.Errorf("minute = %+v, want diffs %v", lines, diffs)
				}
			})
		}
	})

	// 2. Run the real held-back eligibility rule through ServeHTTP so reversing
	// !marks.HeldBack or any part of eligible fails immediately, while line
	// wrapping never affects this test.
	t.Run("runtime_held_back_eligibility", func(t *testing.T) {
		findID := func(prefix string, wantHeld bool) string {
			for i := 0; ; i++ {
				id := fmt.Sprintf("%s-%d", prefix, i)
				if marks.HeldBack(id, marks.StepHeartbeatAnswers) == wantHeld {
					return id
				}
			}
		}
		heldID := findID("gwa-vocab-held", true)
		answeredID := findID("gwa-vocab-ans", false)
		share := marks.Share(baseRow.WorkspaceID, marks.StepHeartbeatAnswers)
		if share == 99 {
			t.Fatal("no share leaves another workspace out")
		}
		notAnswered := "ws-other-0"
		for i := 1; marks.Share(notAnswered, marks.StepHeartbeatAnswers) <= share; i++ {
			notAnswered = fmt.Sprintf("ws-other-%d", i)
		}

		settledVec := heartbeatVectorNamed(t, "refuse_settled_row")
		settledBaseRow := settledVec.Row.toSettleRow(t)
		makeRow := func(t *testing.T, src store.SettleRow, authID, ws string) (store.SettleRow, string) {
			t.Helper()
			r := hbRowCopy(t, src, func(sr *store.SettleRow, obj *pyjson.Object) {
				sr.AuthorizationID = authID
				sr.WorkspaceID = ws
				hbSetObjectField(obj, "id", authID)
				hbSetObjectField(obj, "workspace_id", ws)
			})
			return r, hbRewriteRequestField(t, vec.RequestBody, "authorization_id", authID)
		}

		type hbCase struct {
			name         string
			authID       string
			setup        func(*testing.T, *hbHarness) string
			pyStatus     int
			pyBody       string
			pyBy         string // who refused, when it is not Python itself
			opts         func(*hbOpts)
			each         func(*hbHarness)         // before each time that it comes
			python       func(*hbHarness)         // before Python answers it
			send         func(*hbHarness, string) // where no request leads
			wantOwner    int
			wantUpstream int
			wantHeldBack map[string]int64
		}
		heldRow := func(t *testing.T, h *hbHarness) string {
			r, body := makeRow(t, baseRow, heldID, baseRow.WorkspaceID)
			h.rows.by[heldID] = r
			return body
		}
		cases := []hbCase{
			{
				name:   "eligible_held_back_goes_to_compare_and_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					r, body := makeRow(t, baseRow, heldID, baseRow.WorkspaceID)
					h.rows.by[heldID] = r
					return body
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{"same": 1},
			},
			{
				name:   "eligible_not_held_back_answers_and_does_not_count_held_back",
				authID: answeredID,
				setup: func(t *testing.T, h *hbHarness) string {
					r, body := makeRow(t, baseRow, answeredID, baseRow.WorkspaceID)
					h.rows.by[answeredID] = r
					return body
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    1,
				wantUpstream: 0,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_settled_row_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					h.rows.by[heldID] = cloneSettledVectorRowWithID(t, settledBaseRow, heldID)
					return hbRewriteRequestField(t, vec.RequestBody, "authorization_id", heldID)
				},
				pyStatus:     http.StatusConflict,
				pyBody:       pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal),
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_not_marked_row_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					r, body := makeRow(t, baseRow, heldID, baseRow.WorkspaceID)
					r.LeaseMark = spanner.NullString{StringVal: marks.Settles, Valid: true}
					r.Payload = spanner.NullString{
						StringVal: strings.Replace(r.Payload.StringVal, `"settle,hb"`, `"settle"`, 1),
						Valid:     true,
					}
					h.rows.by[heldID] = r
					return body
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_unreadable_row_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					r, body := makeRow(t, baseRow, heldID, baseRow.WorkspaceID)
					r.Payload = spanner.NullString{StringVal: "{broken", Valid: true}
					h.rows.by[heldID] = r
					return body
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_missing_row_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, _ *hbHarness) string {
					return hbRewriteRequestField(t, vec.RequestBody, "authorization_id", heldID)
				},
				pyStatus:     http.StatusNotFound,
				pyBody:       pythonRefusalBody(http.StatusNotFound, edgeheartbeat.ReasonUnknownAuthorization),
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_unread_row_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					h.rows.err = errors.New("spanner down")
					return hbRewriteRequestField(t, vec.RequestBody, "authorization_id", heldID)
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
			{
				name:   "ineligible_unanswered_workspace_never_counts_held_back",
				authID: heldID,
				setup: func(t *testing.T, h *hbHarness) string {
					r, body := makeRow(t, baseRow, heldID, notAnswered)
					h.rows.by[heldID] = r
					return body
				},
				pyStatus:     http.StatusOK,
				pyBody:       pySeq1,
				wantOwner:    0,
				wantUpstream: 1,
				wantHeldBack: map[string]int64{},
			},
		}

		// Each other answer that Python can give one of the hundredth has a word of
		// its own in the counts: none of these is a comparison that agreed.
		for end, py := range map[string]struct {
			status   int
			body, by string
		}{
			"owner_refused": {http.StatusConflict, pythonRefusalBody(http.StatusConflict, ownerRuleStaleSeq), "owner"},
			"owner_retry":   {http.StatusServiceUnavailable, pythonOwnerRetryBody(), "owner"},
			"retry":         {http.StatusServiceUnavailable, pythonOwnerRetryBody(), "python"},
			"unanswered":    {http.StatusBadGateway, "", "python"},
			"differs":       {http.StatusOK, "{}", ""},
		} {
			cases = append(cases, hbCase{
				name: "held_back_" + end + "_counts_as_such", authID: heldID, setup: heldRow,
				pyStatus: py.status, pyBody: py.body, pyBy: py.by, wantUpstream: 1,
				wantHeldBack: map[string]int64{end: 1},
			})
		}

		// So has each other end of one that the edge would have answered.
		again := func(h *hbHarness) { h.edge.heartbeats.cache.forget(heldID) }
		settledRow := cloneSettledVectorRowWithID(t, settledBaseRow, heldID)
		// No request gets as far as these two: the path is the heartbeat's own, and
		// a marked row has its envelope.
		byHand := func(change func(*heartbeatJob)) func(*hbHarness, string) {
			return func(h *hbHarness, body string) {
				hp := h.edge.heldPolicy()
				job := &heartbeatJob{
					ctx: context.Background(), body: []byte(body), policy: hp, pol: hp.policy, snapshot: h.edge.heldSnapshot(),
					edge: h.edge, seenPrechecked: true, preRowLoaded: true, preRawRow: h.rows.by[heldID], preRowFound: true,
					traceID: "-", req: h.edge.heartbeats.beginRequest(), slot: h.edge.heartbeats.acquireSlot(),
					answer: make(chan heartbeatAnswer, 1),
				}
				job.req.heldBack = true
				job.preRow, job.preRowStatus = edgeheartbeat.ParseRow(job.preRawRow)
				job.seen = BootSeen{Verdict: Verified, Kid: h.bootKid, Found: true}
				change(job)
				job.deliver(heartbeatAnswer{status: http.StatusOK, body: []byte(pySeq1), complete: true})
				h.edge.heartbeats.compare(job)
			}
		}
		for end, tc := range map[string]hbCase{
			"passed.no_snapshot": {opts: func(o *hbOpts) { o.snapshotExpired = true }, wantUpstream: 1},
			"passed.boot_unread": {
				each: func(h *hbHarness) { h.boots.err = errors.New("boot table down") }, wantUpstream: 1,
			},
			// The rules end between its row and the comparison.
			"passed.no_rules": {
				each: func(h *hbHarness) {
					again(h)
					var over atomic.Bool
					ends := time.Unix(h.edge.heldPolicy().claims.NotAfter, 0)
					h.rows.hook = func(_ context.Context, id string) (store.SettleRow, bool, error) {
						over.Store(true)
						return h.rows.by[id], true, nil
					}
					h.edge.heartbeats.clock = func() time.Time {
						if over.Load() {
							return ends
						}
						return h.clock()
					}
				},
				wantUpstream: 1,
			},
			"passed.boot_unchecked": {send: byHand(func(job *heartbeatJob) { job.seen = BootSeen{Verdict: Unchecked} })},
			"passed.usage_overflow": {
				setup: func(t *testing.T, h *hbHarness) string {
					return hbRewriteRequestField(t, heldRow(t, h), "usage", pyjson.Object{
						{Key: "input_tokens", Value: json.Number("9223372036854775808")}, {Key: "output_tokens", Value: int64(1)},
					})
				},
				send: byHand(func(job *heartbeatJob) { job.preRow.FastpathEnvelope = "" }),
			},
			// It is settled between the edge's read and Python's.
			"row_changed": {
				each: func(h *hbHarness) {
					again(h)
					h.rows.by[heldID], _ = makeRow(t, baseRow, heldID, baseRow.WorkspaceID)
				},
				python: func(h *hbHarness) {
					h.rows.mu.Lock()
					defer h.rows.mu.Unlock()
					h.rows.by[heldID] = settledRow
				},
				pyStatus: http.StatusConflict, pyBody: pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal), wantUpstream: 1,
			},
			// A boot that the edge does not find may be registered since: Python looks.
			"same.would_pass": {
				each:     func(h *hbHarness) { delete(h.boots.by, h.bootKid) },
				pyStatus: http.StatusUnauthorized, pyBody: pythonRefusalBody(http.StatusUnauthorized, edgeheartbeat.ReasonBootNotAccepted), wantUpstream: 1,
			},
			"failed.panic": {
				each: func(h *hbHarness) {
					h.boots.hook = func(context.Context, string) (Boot, bool, error) { panic("boom in boot read") }
				},
				wantUpstream: 1,
			},
		} {
			tc.name, tc.authID, tc.wantHeldBack = "held_back_"+end+"_counts_as_such", heldID, map[string]int64{end: 1}
			if tc.setup == nil {
				tc.setup = heldRow
			}
			if tc.pyStatus == 0 {
				tc.pyStatus, tc.pyBody = http.StatusOK, pySeq1
			}
			cases = append(cases, tc)
		}
		counted := map[string]bool{}
		for _, tc := range cases {
			for end := range tc.wantHeldBack {
				counted[end] = true
			}
		}
		if got := sortedKeys(counted); !slices.Equal(got, want.HeldBack) {
			t.Fatalf("there are cases of the ends %v, want one of each of %v", got, want.HeldBack)
		}

		// The workspaces that the edge answers are named, or have a share, which is
		// what production gives: the least share that has this one.
		ways := []struct {
			name string
			opts hbOpts
		}{
			{"named", hbOpts{answerWorkspaces: []string{baseRow.WorkspaceID}}},
			{"percent", hbOpts{answerPercent: share + 1}},
		}
		for i := range len(cases) * len(ways) {
			tc, way := cases[i/len(ways)], ways[i%len(ways)]
			t.Run(tc.name+"/"+way.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					adm := &hbFakeAdmitter{
						fn: func(_ context.Context, hb frontdoor.HeartbeatOf) frontdoor.HeartbeatAnswer {
							return hbAcceptedAnswer(deadline, hb)
						},
					}
					opts := way.opts
					opts.admitter = adm
					if tc.opts != nil {
						tc.opts(&opts)
					}
					h := newHeartbeatHarness(t, opts)
					body := tc.setup(t, h)
					comes := func() {
						if tc.each != nil {
							tc.each(h)
						}
						if tc.send != nil {
							tc.send(h, body)
						} else {
							h.sendSigned(body)
						}
						h.waitEnd()
					}
					h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
						if tc.python != nil {
							tc.python(h)
						}
						w.Header().Set("Content-Type", "application/json")
						if tc.pyStatus != http.StatusOK {
							w.Header().Set(heartbeatRefusalByHeader, cmp.Or(tc.pyBy, "python"))
						}
						w.WriteHeader(tc.pyStatus)
						_, _ = w.Write([]byte(tc.pyBody))
					})
					// Its minute, a quiet one, and the last, in which it comes twice more.
					const inAll = 3
					comes()
					h.edge.heartbeats.flush(false)
					h.edge.heartbeats.flush(false)
					for range inAll - 1 {
						comes()
					}
					h.edge.WaitHeartbeats(context.Background())

					if adm.count() != inAll*tc.wantOwner || h.upstreamCount() != inAll*tc.wantUpstream {
						t.Fatalf("owner=%d upstream=%d, want %d and %d of each of %d",
							adm.count(), h.upstreamCount(), tc.wantOwner, tc.wantUpstream, inAll)
					}
					h.logs.mu.Lock()
					allLogs := append([]string(nil), h.logs.lines...)
					h.logs.mu.Unlock()
					var gotHeld []map[string]int64
					for _, l := range allLogs {
						if strings.HasPrefix(l, heartbeatsTotalPrefix) {
							var held map[string]int64
							if err := json.Unmarshal([]byte(logFields(l)["held_back"]), &held); err != nil {
								t.Fatalf("parse held_back: %v", err)
							}
							gotHeld = append(gotHeld, held)
						}
					}
					want, last := tc.wantHeldBack, map[string]int64{}
					for word, n := range want {
						last[word] = inAll * n
					}
					if !slices.EqualFunc(gotHeld, []map[string]int64{want, want, last}, maps.Equal) {
						t.Fatalf("held_back = %v, want %v in each of two minutes and then %v", gotHeld, want, last)
					}
				})
			})
		}
	})

	// 3. Read this package and package edgeheartbeat as Go,
	// to verify that no end word exists outside edge_heartbeat_words_v1.json. What
	// each word is worth is asked of go/types, so that how it is written, wrapped
	// or put together from constants makes no difference.
	t.Run("ast_complete_vocabulary", func(t *testing.T) {
		module := goModule{t: t, read: map[string]*types.Package{}}
		verdicts := checkGo(t, filepath.Join("..", "edgeheartbeat"), module)
		edge := checkGo(t, ".", module)
		edge.followEnds(t)
		refused := verdicts.strings(t, "Reason", "")
		preOwner := verdicts.strings(t, "Pass", "PassCause")
		delete(preOwner, "PassNone")

		// What is known only as the edge runs: whose words come after which text.
		const (
			fromTheRow   = "passed."
			fromTheRules = "answered."
			fromTheOwner = "answered.owner_"
			fromAnAnswer = "asked."
		)
		whose := map[word][]string{
			{fromTheRow, "PassCause"}:            slices.Collect(maps.Values(preOwner)),
			{fromTheRules, "Verdict.Reason"}:     slices.Collect(maps.Values(refused)),
			{fromTheOwner, "HeartbeatHold.Rule"}: slices.Concat(ownersRules[frontdoor.Stale], ownersRules[frontdoor.Rejected]),
			{fromAnAnswer, "Status"}:             nil,
		}
		for _, status := range frontdoor.HeartbeatStatuses {
			whose[word{fromAnAnswer, "Status"}] = append(whose[word{fromAnAnswer, "Status"}], string(status))
		}
		// Of a function that gives an end: each that it returns, and if its results
		// have names, what it makes of that one, which a bare return gives.
		givenEnds := func(fn *ast.FuncDecl, at int, record func(ast.Expr)) {
			var names []*ast.Ident
			for _, field := range fn.Type.Results.List {
				names = append(names, field.Names...)
			}
			if len(names) > 0 {
				record(names[at])
				edge.madeBeforeEachBareReturn(t, fn, names[at])
			}
			many := edge.info.Defs[fn.Name].Type().(*types.Signature).Results().Len()
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.FuncLit:
					return false // its returns are its own
				case *ast.ReturnStmt:
					switch len(x.Results) {
					case 0:
					case many:
						record(x.Results[at])
					default:
						t.Errorf("%s returns what another function gives, which is not read here", fn.Name.Name)
					}
				}
				return true
			})
		}
		collectEnds := func(inspect func(func(ast.Node) bool)) map[string]bool {
			ends := map[string]bool{}
			recordExpr := func(expr ast.Expr) {
				for _, w := range edge.words(t, expr) {
					switch {
					case w == word{then: givenElsewhere}:
					case w.then != "":
						after, ok := whose[w]
						if !ok {
							t.Errorf("no words are known for an end %q and then a %s", w.text, w.then)
						}
						for _, last := range after {
							ends[w.text+last] = true
						}
					case w.text != "":
						ends[w.text] = true
					default:
						t.Error("an end can be of no word")
					}
				}
			}
			inspect(func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CallExpr:
					if end := edge.endOf(x); end != nil {
						recordExpr(end)
					}
				case *ast.FuncDecl:
					if at, ok := edge.givesEnd[edge.info.Defs[x.Name]]; ok {
						givenEnds(x, at, recordExpr)
					}
				}
				return true
			})
			return ends
		}

		allEnds := collectEnds(edge.inspect)
		allEnds["arrived"] = true
		if got := sortedKeys(allEnds); !slices.Equal(got, want.Totals) {
			t.Fatalf("AST totals = %v, want %v", got, want.Totals)
		}

		// Held-back ends are the ends that a comparison comes to, in whatever
		// functions, for an already-read eligible open second-marked row.
		cmpEnds := collectEnds(func(each func(ast.Node) bool) {
			for _, fn := range edge.reached(t, (*heartbeats).compare) {
				ast.Inspect(fn, each)
			}
		})
		for _, preRow := range []string{
			"gap.body", "passed.body", "passed.row_canceled", "passed.row_unread",
			"passed.not_marked", "passed.row_unreadable",
		} {
			if !cmpEnds[preRow] {
				t.Fatalf("expected pre-row end %q in compare", preRow)
			}
			delete(cmpEnds, preRow)
		}
		if got := sortedKeys(cmpEnds); !slices.Equal(got, want.HeldBack) {
			t.Fatalf("AST held_back = %v, want %v", got, want.HeldBack)
		}
	})
}
