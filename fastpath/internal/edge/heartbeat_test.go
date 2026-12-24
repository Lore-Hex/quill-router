package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	hbTestToken = "hb-test-internal-token"
	hbDiffPref  = "<3>fastpath.heartbeat_differs "
)

type hbVectorFile struct {
	Generator    string            `json:"generator"`
	HashCases    []json.RawMessage `json:"hash_cases"`
	VerdictCases []hbVerdictCase   `json:"verdict_cases"`
	PureCases    []json.RawMessage `json:"pure_cases"`
	RowCases     []json.RawMessage `json:"row_cases"`
	PassCases    []json.RawMessage `json:"pass_cases"`
	StreamCases  []hbStreamCase    `json:"stream_cases"`
}

type hbStreamStep struct {
	Name        string          `json:"name"`
	RequestBody string          `json:"request_body"`
	Boot        hbBootVector    `json:"boot"`
	Expect      hbVerdictExpect `json:"expect"`
	PreOwner    hbVerdictExpect `json:"pre_owner"`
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

type hbVerdictExpect struct {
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

type hbVerdictCase struct {
	Name             string              `json:"name"`
	CatalogEndpoints []hbCatalogEndpoint `json:"catalog_endpoints"`
	HeartbeatEnabled bool                `json:"heartbeat_enabled"`
	TypedRecords     bool                `json:"typed_records"`
	RowFound         bool                `json:"row_found"`
	Row              *settleVectorRow    `json:"row"`
	RequestBody      string              `json:"request_body"`
	Boot             hbBootVector        `json:"boot"`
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
	cfg := Config{
		Token:     hbTestToken,
		Upstream:  upstream,
		Boots:     h.boots,
		Clock:     h.clock,
		Transport: rt,
		Logf:      h.logs.logf,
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
		e.heartbeats.ended = func(number int64, authID string, seq int64, end, diffClass string) {
			h.endedCh <- hbEndEvent{number: number, authID: authID, seq: seq, end: end, diffClass: diffClass}
		}
	}
	h.edge = e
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
