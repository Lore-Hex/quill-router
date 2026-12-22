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
	mu    sync.Mutex
	by    map[string]store.SettleRow
	reads map[string]int
	err   error
	hook  func(ctx context.Context, id string) (store.SettleRow, bool, error)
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

func (f *hbFakeRows) readCount(id string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.reads[id]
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

	cfg := Config{
		Token:     hbTestToken,
		Upstream:  upstream,
		Boots:     h.boots,
		Clock:     h.clock,
		Transport: transport,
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
		cfg.Heartbeats = &HeartbeatConfig{
			Rows:       h.rows,
			AtOnce:     opts.atOnce,
			ReadWithin: opts.readWithin,
			CacheSize:  opts.cacheSize,
			LogDiff: func(line string) {
				h.diffMu.Lock()
				h.diffs = append(h.diffs, "<3>"+line)
				h.diffMu.Unlock()
			},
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
			h.edge.WaitHeartbeats()
			h.logs.mu.Lock()
			aparts := 0
			for _, l := range h.logs.lines {
				if strings.Contains(l, "fastpath.heartbeat_apart ") && strings.Contains(l, "end=owner_refused ") {
					aparts++
				}
			}
			h.logs.mu.Unlock()
			if aparts != 5 {
				t.Fatalf("expected 5 owner_refused apart lines, got %d", aparts)
			}
		})
	})

	t.Run("owner_retry_and_unanswered_and_gap_body", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			h := newHeartbeatHarness(t, hbOpts{})
			row := acceptVec.Row.toSettleRow(t)
			h.rows.by[row.AuthorizationID] = row

			// 1. owner_retry (503 owner unavailable)
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_retry" {
				t.Fatalf("owner_retry: got %+v", ev)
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
			if got := h.lastUpstream().headers.Get(VerdictHeader); got != string(Unread) {
				t.Fatalf("X-TR-Edge-Boot = %q, want %q", got, Unread)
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
				body:     []byte(acceptVec.RequestBody),
				at:       h.clock(),
				policy:   hp,
				pol:      hp.policy,
				snapshot: hs,
				seen:     BootSeen{Verdict: Unchecked},
				traceID:  "-",
				req:      req,
				slot:     slot,
				answer:   make(chan heartbeatAnswer, 1),
			}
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

	t.Run("passed_settled_since_cached_vs_open_diff", func(t *testing.T) {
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

			// Re-warm cache, then genuinely settle the row in Spanner -> passed.settled_since_cached!
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				_, _ = w.Write([]byte(okBody))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "same" {
				t.Fatalf("re-warm cache: got %+v", ev)
			}
			settledRow := baseRow
			settledRow.Settled = true
			h.rows.by[baseRow.AuthorizationID] = settledRow
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusConflict, edgeheartbeat.ReasonAlreadyTerminal)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "passed.settled_since_cached" {
				t.Fatalf("genuinely settled cached row: got %+v, want passed.settled_since_cached", ev)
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

			// Retry (503 owner unavailable): forgets row -> next read is #3.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(pythonOwnerRetryBody()))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "owner_retry" || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("owner retry: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			warm(3)

			// Finished (404 unknown_authorization by=python): forgets row -> next read is #4.
			h.setUpstream(func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				w.Header().Set(heartbeatRefusalByHeader, "python")
				w.WriteHeader(http.StatusNotFound)
				_, _ = w.Write([]byte(pythonRefusalBody(http.StatusNotFound, edgeheartbeat.ReasonUnknownAuthorization)))
			})
			h.sendSigned(acceptVec.RequestBody)
			if ev := h.waitEnd(); ev.end != "differs" || h.edge.heartbeats.cache.len() != 0 {
				t.Fatalf("404 forget: ev=%+v cache=%d", ev, h.edge.heartbeats.cache.len())
			}
			warm(4)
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
			g := c.beginRead(parsed.AuthorizationID)
			c.forget(parsed.AuthorizationID)
			c.finishRead(parsed.AuthorizationID, g, parsed, now)
			if _, hit := c.get(parsed.AuthorizationID, now); hit || c.len() != 0 {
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
		h.edge.WaitHeartbeats()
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
