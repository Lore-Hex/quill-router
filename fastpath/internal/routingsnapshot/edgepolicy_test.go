package routingsnapshot

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
)

// The edge policy golden files (scripts/fastpath/edge_policy_vectors.py,
// E2 P2): issued 2026-10-19T00:00Z, signed by the routing snapshot's TEST
// key under the edge-policy typ.
const (
	policyIssuedAt = 1792368000
	policyNotAfter = policyIssuedAt + PolicyLifetimeSeconds
)

func policyGolden(t *testing.T) (manifestFile, []byte) {
	t.Helper()
	var m manifestFile
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_v1.manifest.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&m); err != nil {
		t.Fatal(err)
	}
	return m, testdata(t, "edge_policy_v1.body.json")
}

func policyOptions(m manifestFile, now int64) PolicyVerifyOptions {
	return PolicyVerifyOptions{VerifyOptions: goldenOptions(m, now), Skew: 1}
}

// testKeySigner signs as the golden files' TEST key, derived from the public
// seed in scripts/fastpath/routing_snapshot_vectors.py, so a golden case can
// be any body the publisher could have signed with it.
func testKeySigner(t *testing.T, m manifestFile) signer {
	t.Helper()
	seed := sha256.Sum256([]byte("trustedrouter routing snapshot v1 golden-file TEST key; not a secret"))
	private := ed25519.NewKeyFromSeed(seed[:])
	s := signer{private, goldenKey(t, m)}
	if !bytes.Equal(private.Public().(ed25519.PublicKey), s.key.PublicKey) {
		t.Fatal("the seed does not derive the golden files' TEST key")
	}
	return s
}

func (s signer) policyClaimsFor(t *testing.T, body []byte) PolicyClaims {
	t.Helper()
	p, err := ParseEdgePolicy(body)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(body)
	return PolicyClaims{Aud: s.key.Aud, Iss: s.key.Iss, IssuedAt: p.IssuedAt, NotAfter: p.NotAfter, Plane: p.Plane,
		SHA256: hex.EncodeToString(sum[:]), Size: int64(len(body)), V: 1}
}

func (s signer) policyHeader(typ string) []byte {
	return canonical(jwsHeader{Alg: "EdDSA", Kid: s.key.Kid, Typ: typ})
}

func (s signer) signPolicy(t *testing.T, body []byte) string {
	t.Helper()
	return s.sign(s.policyHeader(PolicyTyp), canonical(s.policyClaimsFor(t, body)))
}

// policyIssued is the golden body issued at another instant, its window
// moved with it: what another Cloud Run instance's publisher signs.
func policyIssued(t *testing.T, body []byte, issuedAt int64) []byte {
	t.Helper()
	out := body
	for _, field := range []struct {
		name   string
		offset int64
	}{{"issued_at", 0}, {"refresh_at", PolicyRefreshSeconds}, {"not_after", PolicyLifetimeSeconds}} {
		from := fmt.Sprintf(`"%s":%d`, field.name, policyIssuedAt+field.offset)
		to := fmt.Sprintf(`"%s":%d`, field.name, issuedAt+field.offset)
		if bytes.Count(out, []byte(from)) != 1 {
			t.Fatalf("the golden body has no single %s", from)
		}
		out = bytes.Replace(out, []byte(from), []byte(to), 1)
	}
	return out
}

// TestTheGoldenPolicyVerifies holds Go's edge-policy verifier to the files
// tests/test_edge_policy_publish.py holds Python's to, field by field.
func TestTheGoldenPolicyVerifies(t *testing.T) {
	m, raw := policyGolden(t)
	if !m.TestKey || m.Kid != TestKID || m.PublicKey != TestPublicKey || m.Purpose != Purpose ||
		m.Generator != "scripts/fastpath/edge_policy_vectors.py" {
		t.Fatalf("the golden policy must be signed by the named test key, not %+v", m)
	}
	p, c, err := VerifyEdgePolicy(m.JWS, []TrustedKey{goldenKey(t, m)}, raw, policyOptions(m, policyIssuedAt))
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	want := PolicyClaims{Aud: m.Aud, Iss: m.Iss, IssuedAt: policyIssuedAt, NotAfter: policyNotAfter, Plane: goldenPlane,
		SHA256: hex.EncodeToString(sum[:]), Size: int64(len(raw)), V: 1}
	if c != want {
		t.Fatalf("claims %+v, want %+v", c, want)
	}
	digest := func(label string) string {
		s := sha256.Sum256([]byte(label))
		return "sha256:" + hex.EncodeToString(s[:])
	}
	monitor := "e4b55020e0693f129b6580f704d47899e84dfbca5169d6b0f92a4b0159bed9b9"
	wantPolicy := EdgePolicy{
		V: 1, Kind: PolicyKind, Plane: goldenPlane,
		IssuedAt: policyIssuedAt, RefreshAt: policyIssuedAt + 15, NotAfter: policyNotAfter,
		AcceptedImageDigests: slices.Sorted(slices.Values([]string{digest("synthetic enclave image 1"),
			digest("synthetic enclave image 2"), digest("synthetic enclave image 3")})),
		StageD: StageDSetting{EligibilityEnabled: true, HeartbeatEnabled: true, RequireHeartbeatDeclaration: false,
			PilotWorkspaces: []string{"ws-synthetic-stage-d-a", "ws-synthetic-stage-d-b"}},
		RecordsDurable: true, FastpathPilotEnabled: true,
		FastpathPilotWorkspaces:           []string{"ws-synthetic-pilot-1", "ws-synthetic-pilot-2"},
		FastpathPilotRegions:              []string{"us-central1"},
		GatewayAuthorizeMaxInFlightPerKey: 4, MonitorLookupHash: &monitor,
		AsyncSettleShadowPolicy: "shadow-v2", AsyncSettleShadowWorkspaces: []string{"ws-synthetic-async-shadow"},
		ConfiguredRegions: []string{"us-central1", "europe-west4", "us-east4"}, PrimaryRegion: "us-central1",
		MultiRegionEnabled: true, InternalModels: []string{"trustedrouter/fortanix-test", "trustedrouter/monitor"},
		AsyncSettle: &AsyncSettle{TicketAuthority: true, TypedRecords: true},
	}
	got, _ := json.Marshal(p)
	wanted, _ := json.Marshal(wantPolicy)
	if !bytes.Equal(got, wanted) {
		t.Fatalf("policy\n%s\nwant\n%s", got, wanted)
	}
	if raw[len(raw)-1] == '\n' {
		t.Fatal("the body has no trailing newline")
	}
}

// TestEachVerifierRefusesTheOthersManifest: decision 9. The snapshot
// verifier refuses the policy's golden manifest on its typ, the policy
// verifier the snapshot's, and a policy body re-signed under the snapshot's
// typ (with the TEST key, the golden "wrong typ" case) is refused too.
func TestEachVerifierRefusesTheOthersManifest(t *testing.T) {
	pm, policyRaw := policyGolden(t)
	sm, snapshotRaw := golden(t)
	keys := []TrustedKey{goldenKey(t, pm)}
	if _, _, err := Verify(pm.JWS, keys, policyRaw, goldenOptions(pm, policyIssuedAt)); reason(err) != "type" {
		t.Errorf("the snapshot verifier given the policy manifest: %q", reason(err))
	}
	if _, _, err := VerifyEdgePolicy(sm.JWS, keys, snapshotRaw, policyOptions(sm, policyIssuedAt)); reason(err) != "type" {
		t.Errorf("the policy verifier given the snapshot manifest: %q", reason(err))
	}
	s := testKeySigner(t, pm)
	claims := canonical(s.policyClaimsFor(t, policyRaw))
	if _, _, err := VerifyEdgePolicy(s.sign(s.policyHeader(PolicyTyp), claims), keys, policyRaw, policyOptions(pm, policyIssuedAt)); err != nil {
		t.Fatalf("the positive control, the same claims under the policy typ: %v", err)
	}
	for _, typ := range []string{Typ, "tr-edge-policy-v2", "tr-edge-policy"} {
		token := s.sign(s.policyHeader(typ), claims)
		if _, _, err := VerifyEdgePolicy(token, keys, policyRaw, policyOptions(pm, policyIssuedAt)); reason(err) != "type" {
			t.Errorf("typ %q: %q", typ, reason(err))
		}
	}
}

// TestPolicyVerifyRefusals: each refusal beside its positive control.
func TestPolicyVerifyRefusals(t *testing.T) {
	m, raw := policyGolden(t)
	keys := []TrustedKey{goldenKey(t, m)}
	check := func(name, want string, token string, body []byte, o PolicyVerifyOptions) {
		t.Helper()
		_, _, err := VerifyEdgePolicy(token, keys, body, o)
		if got := reason(err); (want == "" && err != nil) || (want != "" && got != want) {
			t.Errorf("%s: want %q, got %q", name, want, got)
		}
	}
	opts := policyOptions(m, policyIssuedAt)

	// Freshness: issued_at <= now + 1 s of skew, now < not_after. A stale
	// body (the golden at its not_after) and one from too far ahead.
	check("issued now", "", m.JWS, raw, opts)
	check("one second of skew", "", m.JWS, raw, policyOptions(m, policyIssuedAt-1))
	check("last second", "", m.JWS, raw, policyOptions(m, policyNotAfter-1))
	check("stale", "edge policy freshness", m.JWS, raw, policyOptions(m, policyNotAfter))
	check("long stale", "edge policy freshness", m.JWS, raw, policyOptions(m, policyNotAfter+3600))
	check("from the future", "edge policy freshness", m.JWS, raw, policyOptions(m, policyIssuedAt-2))
	noSkew := policyOptions(m, policyIssuedAt-1)
	noSkew.Skew = 0
	check("skew off", "edge policy freshness", m.JWS, raw, noSkew)
	// A negative skew is refused outright, even where now - 1 would pass.
	negative := policyOptions(m, policyIssuedAt+5)
	negative.Skew = -1
	check("negative skew", "edge policy freshness", m.JWS, raw, negative)
	negative.Skew = 0
	check("negative skew's control", "", m.JWS, raw, negative)

	production := opts
	production.AllowTestKey = false
	check("test key", "test key outside test mode", m.JWS, raw, production)
	otherPlane := opts
	otherPlane.ExpectedPlane = Plane{Cloud: "gcp", Region: "europe-west4"}
	check("plane", "manifest plane", m.JWS, raw, otherPlane)
	otherAud := opts
	otherAud.ExpectedAud = "tr-some-other-consumer"
	check("audience", "manifest audience", m.JWS, raw, otherAud)

	// The binding: the bytes, their size, and the body's window and plane.
	altered := bytes.Replace(raw, []byte(`"ws-synthetic-pilot-1"`), []byte(`"ws-synthetic-pilot-0"`), 1)
	if bytes.Equal(altered, raw) {
		t.Fatal("the alteration must change the body")
	}
	check("sha256", "manifest binding", m.JWS, altered, opts)
	check("size", "manifest binding", m.JWS, append(bytes.Clone(raw), ' '), opts)

	s := testKeySigner(t, m)
	claims := s.policyClaimsFor(t, raw)
	header := s.policyHeader(PolicyTyp)
	check("re-signed", "", s.sign(header, canonical(claims)), raw, opts)
	window := claims
	window.NotAfter++
	check("claims window", "manifest binding", s.sign(header, canonical(window)), raw, opts)
	plane := claims
	plane.Plane.Region = "europe-west4"
	check("claims plane", "manifest plane", s.sign(header, canonical(plane)), raw, opts)
	// The body names another plane than the claims (which name the
	// verifier's own, and bind these exact bytes).
	otherBody := bytes.Replace(raw, []byte(`"plane":{"cloud":"gcp","region":"us-central1"}`),
		[]byte(`"plane":{"cloud":"gcp","region":"europe-west4"}`), 1)
	if bytes.Equal(otherBody, raw) {
		t.Fatal("the plane mutation does not apply")
	}
	bodyPlane := s.policyClaimsFor(t, otherBody)
	bodyPlane.Plane = goldenPlane
	check("body plane", "manifest binding", s.sign(header, canonical(bodyPlane)), otherBody, opts)
	bodyPlaneControl := s.policyClaimsFor(t, otherBody)
	check("body plane's control", "", s.sign(header, canonical(bodyPlaneControl)), otherBody, PolicyVerifyOptions{
		VerifyOptions: VerifyOptions{Now: policyIssuedAt, ExpectedPlane: bodyPlaneControl.Plane, ExpectedAud: m.Aud, AllowTestKey: true},
		Skew:          1})
	issuer := claims
	issuer.Iss = "tr-someone-else"
	check("issuer", "manifest issuer or encoding", s.sign(header, canonical(issuer)), raw, opts)
	snapshotClaims := strings.Replace(string(canonical(claims)), `"issued_at"`, `"compiled_at"`, 1)
	check("snapshot claims", "claims", s.sign(header, []byte(snapshotClaims)), raw, opts)
	extra := strings.Replace(string(canonical(claims)), `"v":1}`, `"v":1,"x":1}`, 1)
	check("claims field", "claims", s.sign(header, []byte(extra)), raw, opts)
	float := strings.Replace(string(canonical(claims)), `"v":1}`, `"v":1.0}`, 1)
	check("float claim", "json", s.sign(header, []byte(float)), raw, opts)
	duplicate := strings.Replace(string(canonical(claims)), `"v":1}`, `"v":1,"v":1}`, 1)
	check("duplicate claim", "json", s.sign(header, []byte(duplicate)), raw, opts)

	// A body the claims bind exactly but that is not a v1 policy.
	notPolicy := bytes.Replace(raw, []byte(`"v":1}`), []byte(`"v":1,"x":1}`), 1)
	bound := claims
	sum := sha256.Sum256(notPolicy)
	bound.SHA256, bound.Size = hex.EncodeToString(sum[:]), int64(len(notPolicy))
	if _, _, err := VerifyEdgePolicy(s.sign(header, canonical(bound)), keys, notPolicy, opts); !strings.HasPrefix(reason(err), "manifest binding: ") {
		t.Errorf("a bound non-policy body verified: %q", reason(err))
	}

	// A later body (another instance's) verifies at its own instant: which
	// copy to keep is the poller's rule, not the verifier's.
	later := policyIssued(t, raw, policyIssuedAt+30)
	check("later body", "", s.signPolicy(t, later), later, policyOptions(m, policyIssuedAt+30))
	check("later body, early", "edge policy freshness", s.signPolicy(t, later), later, opts)
}

// TestParseEdgePolicyRefusals: the strict decoder refuses what
// parse_edge_policy and the canonical check refuse, each beside the golden
// body, which it accepts.
func TestParseEdgePolicyRefusals(t *testing.T) {
	_, raw := policyGolden(t)
	if _, err := ParseEdgePolicy(raw); err != nil {
		t.Fatal(err)
	}
	monitor := `"monitor_lookup_hash":"e4b55020e0693f129b6580f704d47899e84dfbca5169d6b0f92a4b0159bed9b9"`
	nullMonitor := strings.Replace(string(raw), monitor, `"monitor_lookup_hash":null`, 1)
	if p, err := ParseEdgePolicy([]byte(nullMonitor)); err != nil || p.MonitorLookupHash != nil {
		t.Fatalf("a null monitor_lookup_hash is the one null allowed: %v", err)
	}
	emptySets := strings.Replace(string(raw), `"fastpath_pilot_regions":["us-central1"]`, `"fastpath_pilot_regions":[]`, 1)
	if p, err := ParseEdgePolicy([]byte(emptySets)); err != nil || p.FastpathPilotRegions == nil {
		t.Fatalf("an empty set: %v", err)
	}
	cases := []struct{ name, from, to string }{
		{"unknown field", `"v":1}`, `"v":1,"x":1}`},
		{"missing field", `"records_durable":true,`, ``},
		{"float", `"gateway_authorize_max_in_flight_per_key":4`, `"gateway_authorize_max_in_flight_per_key":4.0`},
		{"exponent", `"gateway_authorize_max_in_flight_per_key":4`, `"gateway_authorize_max_in_flight_per_key":4e0`},
		{"duplicate key", `"v":1}`, `"v":1,"v":1}`},
		{"null", `"primary_region":"us-central1"`, `"primary_region":null`},
		{"null set", `"internal_models":[`, `"internal_models":null,"x":[`},
		{"string for a bool", `"records_durable":true`, `"records_durable":"true"`},
		{"int for a bool", `"records_durable":true`, `"records_durable":1`},
		{"bool for an int", `"gateway_authorize_max_in_flight_per_key":4`, `"gateway_authorize_max_in_flight_per_key":true`},
		{"spacing", `"v":1}`, `"v": 1}`},
		{"trailing newline", `"v":1}`, "\"v\":1}\n"},
		{"escape", `"primary_region":"us-central1"`, "\"primary_region\":\"us-c" + string(rune(0x5c)) + "u0065ntral1\""},
		{"version", `"v":1}`, `"v":2}`},
		{"kind", `"kind":"tr-edge-policy"`, `"kind":"tr-routing-snapshot"`},
		{"window", `"refresh_at":1792368015`, `"refresh_at":1792368016`},
		{"lifetime", `"not_after":1792368060`, `"not_after":1792368120`},
		{"unsorted set", `["ws-synthetic-pilot-1","ws-synthetic-pilot-2"]`, `["ws-synthetic-pilot-2","ws-synthetic-pilot-1"]`},
		{"repeated set", `["ws-synthetic-pilot-1","ws-synthetic-pilot-2"]`, `["ws-synthetic-pilot-1","ws-synthetic-pilot-1"]`},
		{"digest", `"sha256:5070204bd1f3`, `"sha256:X070204bd1f3`},
		{"in-flight zero", `"gateway_authorize_max_in_flight_per_key":4`, `"gateway_authorize_max_in_flight_per_key":0`},
		{"negative", `"gateway_authorize_max_in_flight_per_key":4`, `"gateway_authorize_max_in_flight_per_key":-4`},
		{"monitor hash", monitor, `"monitor_lookup_hash":"E4B5"`},
		{"primary outside", `"primary_region":"us-central1"`, `"primary_region":"us-west1"`},
		{"repeated region", `["us-central1","europe-west4","us-east4"]`, `["us-central1","europe-west4","us-central1"]`},
		{"no regions", `"configured_regions":["us-central1","europe-west4","us-east4"]`, `"configured_regions":[]`},
		{"pilot region", `"fastpath_pilot_regions":["us-central1"]`, `"fastpath_pilot_regions":["US-central1"]`},
		{"shadow policy", `"async_settle_shadow_policy":"shadow-v2"`, `"async_settle_shadow_policy":"shadow v2"`},
		{"nested unknown", `"require_heartbeat_declaration":false}`, `"require_heartbeat_declaration":false,"x":1}`},
	}
	for _, c := range cases {
		mutated := strings.Replace(string(raw), c.from, c.to, 1)
		if mutated == string(raw) {
			t.Errorf("%s: the mutation does not apply", c.name)
			continue
		}
		if _, err := ParseEdgePolicy([]byte(mutated)); err == nil {
			t.Errorf("%s: accepted", c.name)
		}
	}
	// The same fields in another order: not the canonical encoding.
	reordered := `{"v":1,` + strings.TrimPrefix(strings.Replace(string(raw), `,"v":1}`, `}`, 1), `{`)
	if _, err := ParseEdgePolicy([]byte(reordered)); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("key order: %v", err)
	}
}

// withoutAsyncSettle is the golden body as a publisher before P5 wrote it:
// the async_settle member removed.
func withoutAsyncSettle(t *testing.T, raw []byte) []byte {
	t.Helper()
	member := regexp.MustCompile(`"async_settle":\{[^{}]*\},`)
	if len(member.FindAll(raw, -1)) != 1 {
		t.Fatal("the golden body has no single async_settle object")
	}
	return member.ReplaceAll(raw, nil)
}

// withAsyncSettle is the golden body with an async_settle object in its
// canonical place (just before async_settle_shadow_policy, keys sorted).
func withAsyncSettle(t *testing.T, raw []byte, object string) []byte {
	t.Helper()
	at := []byte(`"async_settle_shadow_policy":`)
	if bytes.Count(raw, at) != 1 {
		t.Fatal("the golden body has no single async_settle_shadow_policy")
	}
	return bytes.Replace(raw, at, append([]byte(`"async_settle":`+object+`,`), at...), 1)
}

// TestTheAsyncSettleObjectIsOptional: G15a (docs/design/
// fast-admission-e2-g15-async.md section 6.1). The golden body without its
// async_settle (P5 publishes it) parses with it nil (unknown); a body with
// the object parses and exposes each of the four booleans as published, in
// every combination, and verifies under a manifest signed for it; null, a
// missing, unknown or non-boolean member, and an object out of canonical
// order are refused.
func TestTheAsyncSettleObjectIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withoutAsyncSettle(t, published)
	if bytes.Contains(raw, []byte(`"async_settle":`)) {
		t.Fatal("the stripped body must have no async_settle")
	}
	p, err := ParseEdgePolicy(raw)
	if err != nil || p.AsyncSettle != nil {
		t.Fatalf("absent async_settle: %v, %+v", err, p)
	}
	for bits := range 16 {
		want := AsyncSettle{AdmissionEnabled: bits&1 != 0, EdgeDecide: bits&2 != 0,
			TicketAuthority: bits&4 != 0, TypedRecords: bits&8 != 0}
		object := fmt.Sprintf(`{"admission_enabled":%t,"edge_decide":%t,"ticket_authority":%t,"typed_records":%t}`,
			want.AdmissionEnabled, want.EdgeDecide, want.TicketAuthority, want.TypedRecords)
		body := withAsyncSettle(t, raw, object)
		got, err := ParseEdgePolicy(body)
		if err != nil || got.AsyncSettle == nil || *got.AsyncSettle != want {
			t.Fatalf("%s: %v, %+v", object, err, got)
		}
		// Every other field is what the golden body says.
		got.AsyncSettle = nil
		if a, b := canonical(got), canonical(p); !bytes.Equal(a, b) {
			t.Fatalf("%s changed another field:\n%s\n%s", object, a, b)
		}
	}
	on := `{"admission_enabled":false,"edge_decide":true,"ticket_authority":true,"typed_records":true}`
	signed := withAsyncSettle(t, raw, on)
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed, policyOptions(m, policyIssuedAt))
	if err != nil || verified.AsyncSettle == nil || !verified.AsyncSettle.EdgeDecide || verified.AsyncSettle.AdmissionEnabled {
		t.Fatalf("a signed body with async_settle: %v, %+v", err, verified)
	}
	for name, object := range map[string]string{
		"null":           `null`,
		"fifth member":   `{"admission_enabled":false,"edge_decide":true,"extra":true,"ticket_authority":true,"typed_records":true}`,
		"missing member": `{"admission_enabled":false,"edge_decide":true,"ticket_authority":true}`,
		"empty object":   `{}`,
		"null member":    `{"admission_enabled":null,"edge_decide":true,"ticket_authority":true,"typed_records":true}`,
		"string member":  `{"admission_enabled":"false","edge_decide":true,"ticket_authority":true,"typed_records":true}`,
		"int member":     `{"admission_enabled":0,"edge_decide":true,"ticket_authority":true,"typed_records":true}`,
		"not an object":  `true`,
		"an array":       `[false,true,true,true]`,
		"unsorted":       `{"edge_decide":true,"admission_enabled":false,"ticket_authority":true,"typed_records":true}`,
		"duplicate":      `{"admission_enabled":false,"admission_enabled":false,"edge_decide":true,"ticket_authority":true,"typed_records":true}`,
	} {
		if got, err := ParseEdgePolicy(withAsyncSettle(t, raw, object)); err == nil {
			t.Errorf("%s: accepted as %+v", name, got.AsyncSettle)
		}
	}
	// The positive control for the refusals: the same splice accepts the
	// object they each break.
	if _, err := ParseEdgePolicy(withAsyncSettle(t, raw, on)); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// TestTheAdmissionWorkspacesMemberIsOptional (docs/design/
// fast-admission-e2-g15-async.md section 4.1, per workspace): Go ships
// before Python publishes the member, so an async_settle without
// admission_workspaces parses with it nil and Admits every workspace while
// admission is on (an empty pilot set admits all), none while it is off; a
// body with it parses, Admits exactly the workspaces it names, verifies
// under a manifest signed for it and encodes back to its own bytes. Present
// with admission off, empty, more than 32, unsorted, duplicated, null, a
// workspace outside the pattern, a non-string, a non-array and a member out
// of canonical order are refused.
func TestTheAdmissionWorkspacesMemberIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withoutAsyncSettle(t, published)
	object := func(admission bool, workspaces string) string {
		member := ""
		if workspaces != "" {
			member = `"admission_workspaces":` + workspaces + `,`
		}
		return fmt.Sprintf(`{"admission_enabled":%t,%s"edge_decide":true,"ticket_authority":true,"typed_records":true}`,
			admission, member)
	}
	for _, admission := range []bool{false, true} {
		p, err := ParseEdgePolicy(withAsyncSettle(t, raw, object(admission, "")))
		if err != nil || p.AsyncSettle == nil || p.AsyncSettle.AdmissionWorkspaces != nil {
			t.Fatalf("absent admission_workspaces: %v, %+v", err, p)
		}
		for _, ws := range []string{"ws_a", "ws_b", "anything"} {
			if p.AsyncSettle.Admits(ws) != admission {
				t.Errorf("absent admission_workspaces, admission %v: Admits(%s) %v", admission, ws, !admission)
			}
		}
	}
	thirtyTwo := make([]string, 32)
	for i := range thirtyTwo {
		thirtyTwo[i] = fmt.Sprintf("ws_%02d", i)
	}
	for _, set := range [][]string{{"ws_b"}, {"ws_a", "ws_c"}, {"org:ws/1", "ws-2", "ws_3"}, thirtyTwo} {
		listed, _ := json.Marshal(set)
		body := withAsyncSettle(t, raw, object(true, string(listed)))
		p, err := ParseEdgePolicy(body)
		if err != nil || p.AsyncSettle == nil || p.AsyncSettle.AdmissionWorkspaces == nil ||
			!slices.Equal(*p.AsyncSettle.AdmissionWorkspaces, set) {
			t.Fatalf("%s: %v, %+v", listed, err, p)
		}
		for _, ws := range append(slices.Clone(set), "ws_a", "ws_b", "ws_c", "ws_z", "") {
			if got, want := p.AsyncSettle.Admits(ws), slices.Contains(set, ws); got != want {
				t.Errorf("%s: Admits(%q) %v, want %v", listed, ws, got, want)
			}
		}
		// The parsed policy encodes back to the bytes received.
		encoded, err := json.Marshal(p)
		var generic any
		decoder := json.NewDecoder(bytes.NewReader(encoded))
		decoder.UseNumber()
		if err != nil || decoder.Decode(&generic) != nil || !bytes.Equal(canonical(generic), body) {
			t.Fatalf("%s: does not round trip:\n%s\n%s", listed, canonical(generic), body)
		}
	}
	signed := withAsyncSettle(t, raw, object(true, `["ws_b"]`))
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed,
		policyOptions(m, policyIssuedAt))
	if err != nil || !verified.AsyncSettle.Admits("ws_b") || verified.AsyncSettle.Admits("ws_a") {
		t.Fatalf("a signed body with admission_workspaces: %v, %+v", err, verified)
	}
	thirtyThree, _ := json.Marshal(append(slices.Clone(thirtyTwo), "ws_99"))
	for name, body := range map[string][]byte{
		"admission off": withAsyncSettle(t, raw, object(false, `["ws_b"]`)),
		"empty":         withAsyncSettle(t, raw, object(true, `[]`)),
		"thirty-three":  withAsyncSettle(t, raw, object(true, string(thirtyThree))),
		"unsorted":      withAsyncSettle(t, raw, object(true, `["ws_c","ws_a"]`)),
		"duplicate":     withAsyncSettle(t, raw, object(true, `["ws_a","ws_a"]`)),
		"null":          withAsyncSettle(t, raw, object(true, `null`)),
		"null element":  withAsyncSettle(t, raw, object(true, `[null]`)),
		"space":         withAsyncSettle(t, raw, object(true, `["ws a"]`)),
		"empty string":  withAsyncSettle(t, raw, object(true, `[""]`)),
		"too long":      withAsyncSettle(t, raw, object(true, `["`+strings.Repeat("w", 65)+`"]`)),
		"an integer":    withAsyncSettle(t, raw, object(true, `[1]`)),
		"a string":      withAsyncSettle(t, raw, object(true, `"ws_b"`)),
		"an object":     withAsyncSettle(t, raw, object(true, `{"ws_b":true}`)),
		"a bool":        withAsyncSettle(t, raw, object(true, `true`)),
		"misplaced": withAsyncSettle(t, raw,
			`{"admission_enabled":true,"edge_decide":true,"admission_workspaces":["ws_b"],"ticket_authority":true,"typed_records":true}`),
		"duplicate member": withAsyncSettle(t, raw,
			`{"admission_enabled":true,"admission_workspaces":["ws_b"],"admission_workspaces":["ws_b"],"edge_decide":true,"ticket_authority":true,"typed_records":true}`),
	} {
		if got, err := ParseEdgePolicy(body); err == nil {
			t.Errorf("%s: accepted as %+v", name, got.AsyncSettle)
		}
	}
	// The positive control for the refusals: the same splice accepts a set.
	if _, err := ParseEdgePolicy(withAsyncSettle(t, raw, object(true, `["ws_a"]`))); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// TestTheAdmissionExcludedWorkspacesMemberIsOptional (docs/design/
// fast-admission-e2-g15-async.md section 4.5): Go ships before Python
// publishes the member, so an async_settle without it excludes nothing; with
// it, Admits refuses exactly the workspaces it names, with admission_workspaces
// absent (every workspace) or present, and the body verifies under a manifest
// signed for it and encodes back to its own bytes. Present with admission
// off, empty, more than 32, unsorted, duplicated, null, malformed, naming a
// workspace admission_workspaces leaves out, or out of canonical order is
// refused.
func TestTheAdmissionExcludedWorkspacesMemberIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withoutAsyncSettle(t, published)
	object := func(admission bool, excluded, workspaces string) string {
		members := ""
		if excluded != "" {
			members += `"admission_excluded_workspaces":` + excluded + `,`
		}
		if workspaces != "" {
			members += `"admission_workspaces":` + workspaces + `,`
		}
		return fmt.Sprintf(`{"admission_enabled":%t,%s"edge_decide":true,"ticket_authority":true,"typed_records":true}`,
			admission, members)
	}
	probes := []string{"ws_a", "ws_b", "ws_c", "ws_f1", "ws_f2", ""}
	for _, c := range []struct {
		excluded, workspaces string
		admitted             []string
	}{
		// Absent: every workspace (the positive control for the exclusions).
		{"", "", probes},
		// Every workspace but the fast-path ones.
		{`["ws_f1","ws_f2"]`, "", []string{"ws_a", "ws_b", "ws_c", ""}},
		{`["ws_f1"]`, "", []string{"ws_a", "ws_b", "ws_c", "ws_f2", ""}},
		// A pilot set less its fast-path workspaces.
		{`["ws_f1"]`, `["ws_a","ws_f1"]`, []string{"ws_a"}},
		{`["ws_f1","ws_f2"]`, `["ws_f1","ws_f2"]`, nil},
		{"", `["ws_a","ws_f1"]`, []string{"ws_a", "ws_f1"}},
	} {
		body := withAsyncSettle(t, raw, object(true, c.excluded, c.workspaces))
		p, err := ParseEdgePolicy(body)
		if err != nil || p.AsyncSettle == nil || (p.AsyncSettle.AdmissionExcludedWorkspaces == nil) != (c.excluded == "") {
			t.Fatalf("%s %s: %v, %+v", c.excluded, c.workspaces, err, p)
		}
		for _, ws := range probes {
			if got, want := p.AsyncSettle.Admits(ws), slices.Contains(c.admitted, ws); got != want {
				t.Errorf("%s %s: Admits(%q) %v, want %v", c.excluded, c.workspaces, ws, got, want)
			}
		}
		encoded, err := json.Marshal(p)
		var generic any
		decoder := json.NewDecoder(bytes.NewReader(encoded))
		decoder.UseNumber()
		if err != nil || decoder.Decode(&generic) != nil || !bytes.Equal(canonical(generic), body) {
			t.Fatalf("%s %s: does not round trip:\n%s\n%s", c.excluded, c.workspaces, canonical(generic), body)
		}
	}
	// Admission off admits nothing, the member or not.
	if p, err := ParseEdgePolicy(withAsyncSettle(t, raw, object(false, "", ""))); err != nil || p.AsyncSettle.Admits("ws_a") {
		t.Fatalf("admission off: %v, %+v", err, p)
	}
	signed := withAsyncSettle(t, raw, object(true, `["ws_f1"]`, ""))
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed,
		policyOptions(m, policyIssuedAt))
	if err != nil || verified.AsyncSettle.Admits("ws_f1") || !verified.AsyncSettle.Admits("ws_a") {
		t.Fatalf("a signed body with admission_excluded_workspaces: %v, %+v", err, verified)
	}
	thirtyThree := make([]string, 33)
	for i := range thirtyThree {
		thirtyThree[i] = fmt.Sprintf("ws_%02d", i)
	}
	tooMany, _ := json.Marshal(thirtyThree)
	for name, body := range map[string][]byte{
		"admission off":   withAsyncSettle(t, raw, object(false, `["ws_f1"]`, "")),
		"empty":           withAsyncSettle(t, raw, object(true, `[]`, "")),
		"thirty-three":    withAsyncSettle(t, raw, object(true, string(tooMany), "")),
		"unsorted":        withAsyncSettle(t, raw, object(true, `["ws_f2","ws_f1"]`, "")),
		"duplicate":       withAsyncSettle(t, raw, object(true, `["ws_f1","ws_f1"]`, "")),
		"null":            withAsyncSettle(t, raw, object(true, `null`, "")),
		"null element":    withAsyncSettle(t, raw, object(true, `[null]`, "")),
		"space":           withAsyncSettle(t, raw, object(true, `["ws f1"]`, "")),
		"an integer":      withAsyncSettle(t, raw, object(true, `[1]`, "")),
		"a string":        withAsyncSettle(t, raw, object(true, `"ws_f1"`, "")),
		"outside the set": withAsyncSettle(t, raw, object(true, `["ws_f1"]`, `["ws_a"]`)),
		"partly outside":  withAsyncSettle(t, raw, object(true, `["ws_a","ws_f1"]`, `["ws_a"]`)),
		"misplaced": withAsyncSettle(t, raw,
			`{"admission_enabled":true,"admission_workspaces":["ws_f1"],"admission_excluded_workspaces":["ws_f1"],"edge_decide":true,"ticket_authority":true,"typed_records":true}`),
	} {
		if got, err := ParseEdgePolicy(body); err == nil {
			t.Errorf("%s: accepted as %+v", name, got.AsyncSettle)
		}
	}
	// The positive control for the refusals: the same splice accepts a set
	// within admission_workspaces.
	if _, err := ParseEdgePolicy(withAsyncSettle(t, raw, object(true, `["ws_f1"]`, `["ws_a","ws_f1"]`))); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// TestTheAsyncAdmissionVectors (fastpath/testdata/edge_policy_admission_v1.json,
// written by scripts/fastpath/edge_policy_vectors.py; tests/
// test_edge_policy_publish.py holds Python to the same cases): the
// publisher's body for every combination of admission, the async pilot set,
// the fast-path overlap list and the fast-path set, and Python's own
// admission answer for each probe workspace (async_settle_pilot_allows with
// admission on). Admits agrees with Python on every one, so the edge passes
// exactly the async-v1 requests Python would ticket; the members' other
// spellings are refused by both readers. The all-mode rows
// (docs/design/fast-admission-widening.md sections 9 and 9.1) carry
// fastpath_pilot_all. With a named async pilot set they never carry
// admission_excluded_workspaces: with Python's validators met, the pilot set
// alone decides. With the pilot set empty every workspace is admitted but
// the reserved list, which is admission_excluded_workspaces with no
// admission_workspaces beside it. Each combination comes twice, with the
// leased-answer switch (fastpath_edge_async_leased) off and on: on, with
// admission on, the body carries edge_leased and overlap_workspaces, and
// AdmitsLeased agrees with Python's async_settle_admits_request(ws,
// leased=True) per probe, so the edge composes the admission-off answer for
// exactly the leased requests Python answers without a ticket; off, the
// body is the one from before the switch and AdmitsLeased is Admits. The
// leased members' other spellings are refused by both readers, each with an
// error naming its member.
func TestTheAsyncAdmissionVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Probes    []string `json:"probes"`
		Cases     []struct {
			Name          string          `json:"name"`
			Settings      json.RawMessage `json:"settings"`
			Body          string          `json:"body"`
			Accept        bool            `json:"accept"`
			Admits        map[string]bool `json:"admits"`
			AdmitsLeased  map[string]bool `json:"admits_leased"`
			RefusedMember *string         `json:"refused_member"`
		} `json:"cases"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_admission_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, excluded, admitted, left, all, reserved, everyone := 0, 0, 0, 0, 0, 0, 0, 0
	leased, overlap, leasedRefused, leasedOff := 0, 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			if c.RefusedMember != nil {
				// Refused for its member, not for anything else in the body.
				leasedRefused++
				if !strings.Contains(err.Error(), *c.RefusedMember) {
					t.Errorf("%s: refused for %v, not for %s", c.Name, err, *c.RefusedMember)
				}
			}
			continue
		}
		accepted++
		if p.AsyncSettle == nil || len(c.Admits) != len(file.Probes) {
			t.Fatalf("%s: no async_settle or not every probe answered", c.Name)
		}
		if p.AsyncSettle.AdmissionExcludedWorkspaces != nil {
			excluded++
		}
		if p.PilotAll() {
			all++
			if p.AsyncSettle.AdmissionExcludedWorkspaces != nil {
				reserved++
				if p.AsyncSettle.AdmissionWorkspaces != nil {
					t.Errorf("%s: all mode with admission_excluded_workspaces beside a pilot set", c.Name)
				}
			}
			if p.AsyncSettle.AdmissionEnabled && p.AsyncSettle.AdmissionWorkspaces == nil {
				everyone++
			}
		}
		a := p.AsyncSettle
		if a.EdgeLeased != nil {
			leased++
		}
		if a.OverlapWorkspaces != nil {
			overlap++
		}
		if (c.AdmitsLeased == nil) != (a.EdgeLeased == nil) && a.AdmissionEnabled {
			t.Errorf("%s: edge_leased %v with Python's leased answers %v", c.Name, a.EdgeLeased != nil,
				c.AdmitsLeased != nil)
		}
		for _, ws := range file.Probes {
			want, ok := c.Admits[ws]
			if !ok {
				t.Fatalf("%s: no answer for %s", c.Name, ws)
			}
			if got := a.Admits(ws); got != want {
				t.Errorf("%s: Admits(%s) %v, Python's %v", c.Name, ws, got, want)
			}
			if got := a.TakesSettles(ws); got != want {
				t.Errorf("%s: TakesSettles(%s) %v, Python's %v", c.Name, ws, got, want)
			}
			if want {
				admitted++
			} else {
				left++
			}
			wantLeased := want // the switch off: the policy does not say, so Admits
			if c.AdmitsLeased != nil {
				if wantLeased, ok = c.AdmitsLeased[ws]; !ok {
					t.Fatalf("%s: no leased answer for %s", c.Name, ws)
				}
				if want && !wantLeased {
					leasedOff++
				}
			}
			if got := a.AdmitsLeased(ws); got != wantLeased {
				t.Errorf("%s: AdmitsLeased(%s) %v, want %v", c.Name, ws, got, wantLeased)
			}
		}
	}
	if accepted != 144 || refused != 21 || excluded != 22 || all != 80 || reserved != 12 || everyone != 16 ||
		admitted == 0 || left == 0 {
		t.Fatalf("%d accepted (%d with the member, %d in all mode, %d of them with a reserved list and %d "+
			"admitting every other workspace), %d refused, %d admitted and %d left-out answers: not the "+
			"vectors' 144 (22, 80, 12, 16) and 21", accepted, excluded, all, reserved, everyone, refused, admitted, left)
	}
	if leased != 36 || overlap != 14 || leasedRefused != 15 || leasedOff != 59 {
		t.Fatalf("%d with edge_leased, %d with overlap_workspaces, %d leased refusals, %d admitted workspaces "+
			"whose leased requests take no ticket: not the vectors' 36, 14, 15 and 59",
			leased, overlap, leasedRefused, leasedOff)
	}
}

// keyWindowsMember matches a fastpath_pilot_key_windows member, whatever its
// value, so the tests run on a golden body with or without one.
var keyWindowsMember = regexp.MustCompile(`"fastpath_pilot_key_windows":("[^"]*"|[^,]*),`)

// withKeyWindows is the golden body with its fastpath_pilot_key_windows
// member set to value (raw JSON) in its canonical place, just before
// fastpath_pilot_regions; "" removes it.
func withKeyWindows(t *testing.T, raw []byte, value string) []byte {
	t.Helper()
	out := keyWindowsMember.ReplaceAll(raw, nil)
	if value == "" {
		return out
	}
	at := []byte(`"fastpath_pilot_regions":`)
	if bytes.Count(out, at) != 1 {
		t.Fatal("the golden body has no single fastpath_pilot_regions")
	}
	return bytes.Replace(out, at, append([]byte(`"fastpath_pilot_key_windows":`+value+`,`), at...), 1)
}

// TestTheKeyWindowsModeIsOptional (docs/design/fast-admission-e2-key-windows.md
// section 5): Go ships before Python publishes the member, so a body
// without fastpath_pilot_key_windows parses and reads as off, the only form
// of off; a body with it parses "alert" and "enforce" as published, and
// verifies under a manifest signed for it; "off", null, another string,
// another type and a member out of canonical order are refused, as
// Python's parse_edge_policy refuses them.
func TestTheKeyWindowsModeIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withKeyWindows(t, published, "")
	p, err := ParseEdgePolicy(raw)
	if err != nil || p.FastpathPilotKeyWindows != nil || p.KeyWindowsMode() != KeyWindowsOff {
		t.Fatalf("absent fastpath_pilot_key_windows: %v, %+v", err, p)
	}
	for _, mode := range []string{KeyWindowsAlert, KeyWindowsEnforce} {
		body := withKeyWindows(t, raw, `"`+mode+`"`)
		got, err := ParseEdgePolicy(body)
		if err != nil || got.FastpathPilotKeyWindows == nil || got.KeyWindowsMode() != mode {
			t.Fatalf("%s: %v, %+v", mode, err, got)
		}
		// Every other field is what the golden body says.
		got.FastpathPilotKeyWindows = nil
		if a, b := canonical(got), canonical(p); !bytes.Equal(a, b) {
			t.Fatalf("%s changed another field:\n%s\n%s", mode, a, b)
		}
	}
	signed := withKeyWindows(t, raw, `"enforce"`)
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed,
		policyOptions(m, policyIssuedAt))
	if err != nil || verified.KeyWindowsMode() != KeyWindowsEnforce {
		t.Fatalf("a signed body with fastpath_pilot_key_windows: %v, %+v", err, verified)
	}
	for name, value := range map[string]string{
		"off":         `"off"`,
		"null":        `null`,
		"empty":       `""`,
		"upper case":  `"ENFORCE"`,
		"other mode":  `"on"`,
		"padded":      `" off"`,
		"a bool":      `true`,
		"an integer":  `1`,
		"an object":   `{"mode":"off"}`,
		"an array":    `["off"]`,
		"unknown key": `"alert","fastpath_pilot_key_windows_x":"alert"`,
	} {
		if got, err := ParseEdgePolicy(withKeyWindows(t, raw, value)); err == nil {
			t.Errorf("%s: accepted as %v", name, got.KeyWindowsMode())
		}
	}
	// Out of canonical order: the member after fastpath_pilot_regions.
	at := []byte(`"fastpath_pilot_workspaces":`)
	misplaced := bytes.Replace(raw, at, append([]byte(`"fastpath_pilot_key_windows":"alert",`), at...), 1)
	if _, err := ParseEdgePolicy(misplaced); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("a misplaced member: %v", err)
	}
	// The positive control for the refusals: the same splice accepts a mode.
	if _, err := ParseEdgePolicy(withKeyWindows(t, raw, `"alert"`)); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// strictKeysMember matches a fastpath_pilot_strict_keys member, whatever its
// value, so the tests run on a golden body with or without one.
var strictKeysMember = regexp.MustCompile(`"fastpath_pilot_strict_keys":("[^"]*"|[^,]*),`)

// withStrictKeys is the golden body with its fastpath_pilot_strict_keys
// member set to value (raw JSON) in its canonical place, just before
// fastpath_pilot_workspaces; "" removes it.
func withStrictKeys(t *testing.T, raw []byte, value string) []byte {
	t.Helper()
	out := strictKeysMember.ReplaceAll(raw, nil)
	if value == "" {
		return out
	}
	at := []byte(`"fastpath_pilot_workspaces":`)
	if bytes.Count(out, at) != 1 {
		t.Fatal("the golden body has no single fastpath_pilot_workspaces")
	}
	return bytes.Replace(out, at, append([]byte(`"fastpath_pilot_strict_keys":`+value+`,`), at...), 1)
}

// TestTheStrictKeysModeIsOptional (docs/design/fast-admission-e2-strict-keys.md
// section 5): Go ships before Python publishes the member, so a body
// without fastpath_pilot_strict_keys parses and reads as off, the only form
// of off; a body with it parses "shadow" and "enforce" as published, and
// verifies under a manifest signed for it; "off", null, another string,
// another type and a member out of canonical order are refused, as
// Python's parse_edge_policy refuses them.
func TestTheStrictKeysModeIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withStrictKeys(t, published, "")
	p, err := ParseEdgePolicy(raw)
	if err != nil || p.FastpathPilotStrictKeys != nil || p.StrictKeysMode() != StrictKeysOff {
		t.Fatalf("absent fastpath_pilot_strict_keys: %v, %+v", err, p)
	}
	for _, mode := range []string{StrictKeysShadow, StrictKeysEnforce} {
		body := withStrictKeys(t, raw, `"`+mode+`"`)
		got, err := ParseEdgePolicy(body)
		if err != nil || got.FastpathPilotStrictKeys == nil || got.StrictKeysMode() != mode {
			t.Fatalf("%s: %v, %+v", mode, err, got)
		}
		// Every other field is what the golden body says, the key windows'
		// mode among them.
		got.FastpathPilotStrictKeys = nil
		if a, b := canonical(got), canonical(p); !bytes.Equal(a, b) {
			t.Fatalf("%s changed another field:\n%s\n%s", mode, a, b)
		}
		if got.KeyWindowsMode() != p.KeyWindowsMode() {
			t.Fatalf("%s moved the key windows' mode", mode)
		}
	}
	signed := withStrictKeys(t, raw, `"enforce"`)
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed,
		policyOptions(m, policyIssuedAt))
	if err != nil || verified.StrictKeysMode() != StrictKeysEnforce {
		t.Fatalf("a signed body with fastpath_pilot_strict_keys: %v, %+v", err, verified)
	}
	for name, value := range map[string]string{
		"off":           `"off"`,
		"null":          `null`,
		"empty":         `""`,
		"upper case":    `"ENFORCE"`,
		"another mode":  `"alert"`,
		"padded":        `" shadow"`,
		"a bool":        `true`,
		"an integer":    `1`,
		"an object":     `{"mode":"shadow"}`,
		"an array":      `["shadow"]`,
		"unknown key":   `"shadow","fastpath_pilot_strict_keys_x":"shadow"`,
		"windows' name": `"enforce","fastpath_pilot_strict_windows":"enforce"`,
	} {
		if got, err := ParseEdgePolicy(withStrictKeys(t, raw, value)); err == nil {
			t.Errorf("%s: accepted as %v", name, got.StrictKeysMode())
		}
	}
	// Out of canonical order: the member before fastpath_pilot_regions.
	at := []byte(`"fastpath_pilot_regions":`)
	misplaced := bytes.Replace(raw, at, append([]byte(`"fastpath_pilot_strict_keys":"shadow",`), at...), 1)
	if _, err := ParseEdgePolicy(misplaced); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("a misplaced member: %v", err)
	}
	// The positive control for the refusals: the same splice accepts a mode.
	if _, err := ParseEdgePolicy(withStrictKeys(t, raw, `"shadow"`)); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// softCapsMember matches a fastpath_pilot_soft_caps member, whatever its
// value, so the tests run on a golden body with or without one.
var softCapsMember = regexp.MustCompile(`"fastpath_pilot_soft_caps":("[^"]*"|[^,]*),`)

// withSoftCaps is the body with its fastpath_pilot_soft_caps member set to
// value (raw JSON) in its canonical place, just before
// fastpath_pilot_strict_keys when the body carries one and before
// fastpath_pilot_workspaces otherwise; "" removes it.
func withSoftCaps(t *testing.T, raw []byte, value string) []byte {
	t.Helper()
	out := softCapsMember.ReplaceAll(raw, nil)
	if value == "" {
		return out
	}
	at := []byte(`"fastpath_pilot_strict_keys":`)
	if !bytes.Contains(out, at) {
		at = []byte(`"fastpath_pilot_workspaces":`)
	}
	if bytes.Count(out, at) != 1 {
		t.Fatal("the golden body has no single place for fastpath_pilot_soft_caps")
	}
	return bytes.Replace(out, at, append([]byte(`"fastpath_pilot_soft_caps":`+value+`,`), at...), 1)
}

// TestTheSoftCapsModeIsOptional (docs/design/fast-admission-e2-soft-caps.md
// section 5): Go ships before Python publishes the member, so a body without
// fastpath_pilot_soft_caps parses and reads as off, the only form of off; a
// body with it parses "shadow" and "enforce" as published, beside the strict
// keys' member or without it, and verifies under a manifest signed for it;
// "off", null, another string, another type and a member out of canonical
// order are refused, as Python's parse_edge_policy refuses them.
func TestTheSoftCapsModeIsOptional(t *testing.T) {
	m, published := policyGolden(t)
	raw := withSoftCaps(t, withStrictKeys(t, published, ""), "")
	p, err := ParseEdgePolicy(raw)
	if err != nil || p.FastpathPilotSoftCaps != nil || p.SoftCapsMode() != SoftCapsOff {
		t.Fatalf("absent fastpath_pilot_soft_caps: %v, %+v", err, p)
	}
	for _, mode := range []string{SoftCapsShadow, SoftCapsEnforce} {
		for _, strict := range []string{"", `"enforce"`} {
			body := withSoftCaps(t, withStrictKeys(t, raw, strict), `"`+mode+`"`)
			got, err := ParseEdgePolicy(body)
			if err != nil || got.FastpathPilotSoftCaps == nil || got.SoftCapsMode() != mode {
				t.Fatalf("%s beside strict %q: %v, %+v", mode, strict, err, got)
			}
			// Every other field is what the body said without the member,
			// the other two key switches' modes among them.
			if (got.StrictKeysMode() == StrictKeysEnforce) != (strict != "") || got.KeyWindowsMode() != p.KeyWindowsMode() {
				t.Fatalf("%s moved another mode: strict %q windows %q", mode, got.StrictKeysMode(), got.KeyWindowsMode())
			}
			got.FastpathPilotSoftCaps, got.FastpathPilotStrictKeys = nil, nil
			if a, b := canonical(got), canonical(p); !bytes.Equal(a, b) {
				t.Fatalf("%s changed another field:\n%s\n%s", mode, a, b)
			}
		}
	}
	signed := withSoftCaps(t, raw, `"enforce"`)
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(s.signPolicy(t, signed), []TrustedKey{goldenKey(t, m)}, signed,
		policyOptions(m, policyIssuedAt))
	if err != nil || verified.SoftCapsMode() != SoftCapsEnforce {
		t.Fatalf("a signed body with fastpath_pilot_soft_caps: %v, %+v", err, verified)
	}
	for name, value := range map[string]string{
		"off":             `"off"`,
		"null":            `null`,
		"empty":           `""`,
		"upper case":      `"ENFORCE"`,
		"another mode":    `"alert"`,
		"padded":          `" shadow"`,
		"a bool":          `true`,
		"an integer":      `1`,
		"an object":       `{"mode":"shadow"}`,
		"an array":        `["shadow"]`,
		"unknown key":     `"shadow","fastpath_pilot_soft_caps_x":"shadow"`,
		"a factor member": `"enforce","fastpath_pilot_soft_caps_factor":10`,
	} {
		if got, err := ParseEdgePolicy(withSoftCaps(t, raw, value)); err == nil {
			t.Errorf("%s: accepted as %v", name, got.SoftCapsMode())
		}
	}
	// Out of canonical order: the member before fastpath_pilot_regions, and
	// after fastpath_pilot_strict_keys.
	at := []byte(`"fastpath_pilot_regions":`)
	misplaced := bytes.Replace(raw, at, append([]byte(`"fastpath_pilot_soft_caps":"shadow",`), at...), 1)
	if _, err := ParseEdgePolicy(misplaced); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("a misplaced member: %v", err)
	}
	at = []byte(`"fastpath_pilot_workspaces":`)
	after := bytes.Replace(withStrictKeys(t, raw, `"shadow"`), at,
		append([]byte(`"fastpath_pilot_soft_caps":"shadow",`), at...), 1)
	if _, err := ParseEdgePolicy(after); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("the member after the strict keys': %v", err)
	}
	// The positive control for the refusals: the same splice accepts a mode.
	if _, err := ParseEdgePolicy(withSoftCaps(t, raw, `"shadow"`)); err != nil {
		t.Fatalf("the refusals' control: %v", err)
	}
}

// TestTheStreamsMemberVectors: fastpath_edge_streams as Python publishes and
// reads it (scripts/fastpath/edge_policy_vectors.py writes
// edge_policy_streams_v1.json; tests/test_edge_policy_publish.py holds
// Python to the same cases): the publisher's body for every combination of
// its three switches, the member present only with all three on, and the
// member's other spellings, refused by both readers.
func TestTheStreamsMemberVectors(t *testing.T) {
	var file struct {
		Generator string `json:"generator"`
		Cases     []struct {
			Name        string          `json:"name"`
			Switches    map[string]bool `json:"switches"`
			Body        string          `json:"body"`
			Accept      bool            `json:"accept"`
			EdgeStreams bool            `json:"edge_streams"`
		} `json:"cases"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_streams_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, on := 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		if p.EdgeStreams() != c.EdgeStreams {
			t.Errorf("%s: EdgeStreams %v, Python's %v", c.Name, p.EdgeStreams(), c.EdgeStreams)
		}
		if p.EdgeStreams() {
			on++
		}
	}
	if accepted != 8 || refused != 4 || on != 1 {
		t.Fatalf("%d accepted (%d with the member), %d refused: not the vectors' 8 (1) and 4", accepted, on, refused)
	}
}

// TestTheStreamCeilingMemberVectors: fastpath_stream_ceiling as Python
// publishes and reads it (scripts/fastpath/edge_policy_vectors.py writes
// edge_policy_stream_ceiling_v1.json; tests/test_edge_policy_publish.py
// holds Python to the same cases; docs/design/fast-admission-streams.md
// section 12.4, PR 4): the publisher's body with the setting off, the golden
// body with no member, and on, the member true, and the member's other
// spellings, refused by both readers.
func TestTheStreamCeilingMemberVectors(t *testing.T) {
	var file struct {
		Generator string `json:"generator"`
		Cases     []struct {
			Name          string `json:"name"`
			Setting       *bool  `json:"setting"`
			Body          string `json:"body"`
			Accept        bool   `json:"accept"`
			StreamCeiling bool   `json:"stream_ceiling"`
		} `json:"cases"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_stream_ceiling_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, on := 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		if p.StreamCeiling() != c.StreamCeiling || (p.FastpathStreamCeiling != nil) != c.StreamCeiling {
			t.Errorf("%s: StreamCeiling %v, Python's %v", c.Name, p.StreamCeiling(), c.StreamCeiling)
		}
		if p.StreamCeiling() {
			on++
		}
	}
	if accepted != 2 || refused != 4 || on != 1 {
		t.Fatalf("%d accepted (%d with the member), %d refused: not the vectors' 2 (1) and 4", accepted, on, refused)
	}
}

// TestTheStrictStreamsMemberVectors: fastpath_strict_streams as Python
// publishes and reads it (scripts/fastpath/edge_policy_vectors.py writes
// edge_policy_strict_streams_v1.json; tests/test_edge_policy_publish.py holds
// Python to the same cases; docs/design/fast-admission-e2-strict-keys.md
// section 10): the publisher's body with the setting off, the golden body
// with no member, and on, the member true, and the member's other spellings,
// refused by both readers.
func TestTheStrictStreamsMemberVectors(t *testing.T) {
	var file struct {
		Generator string `json:"generator"`
		Cases     []struct {
			Name          string `json:"name"`
			Setting       *bool  `json:"setting"`
			Body          string `json:"body"`
			Accept        bool   `json:"accept"`
			StrictStreams bool   `json:"strict_streams"`
		} `json:"cases"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_strict_streams_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, on := 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		if p.StrictStreams() != c.StrictStreams || (p.FastpathStrictStreams != nil) != c.StrictStreams {
			t.Errorf("%s: StrictStreams %v, Python's %v", c.Name, p.StrictStreams(), c.StrictStreams)
		}
		if p.StrictStreams() {
			on++
		}
	}
	if accepted != 2 || refused != 4 || on != 1 {
		t.Fatalf("%d accepted (%d with the member), %d refused: not the vectors' 2 (1) and 4", accepted, on, refused)
	}
}

// TestTheSettleMarkMemberVectors: both readers take a body with the settle
// marks' members or both refuse it, and they mark the same workspaces.
func TestTheSettleMarkMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name   string   `json:"name"`
			Body   string   `json:"body"`
			Accept bool     `json:"accept"`
			Marked []string `json:"marked"`
		} `json:"cases"`
		Shares json.RawMessage `json:"shares"` // package marks's
		Steps  json.RawMessage `json:"steps"`  // package marks's
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "settle_marks_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, some := 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		marked := []string{}
		for _, workspace := range file.Asked {
			if p.MarksSettles(workspace) {
				marked = append(marked, workspace)
			}
		}
		if !slices.Equal(marked, c.Marked) {
			t.Errorf("%s: marks %v, Python %v", c.Name, marked, c.Marked)
		}
		if len(marked) > 0 && len(marked) < len(file.Asked) {
			some++
		}
	}
	if accepted != 7 || refused != 14 || some != 5 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d mark some), %d refused, %d asked of: not the vectors' 7 (5), 14 and 102",
			accepted, some, refused, len(file.Asked))
	}
}

// TestTheHeartbeatMarkMemberVectors: both readers take a body with the
// heartbeat marks' members or both refuse it, and they mark the same workspaces.
func TestTheHeartbeatMarkMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name   string   `json:"name"`
			Body   string   `json:"body"`
			Accept bool     `json:"accept"`
			Marked []string `json:"marked"`
		} `json:"cases"`
		Shares json.RawMessage `json:"shares"` // package marks's
		Steps  json.RawMessage `json:"steps"`  // package marks's
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "heartbeat_marks_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, some := 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		marked := []string{}
		for _, workspace := range file.Asked {
			if p.MarksHeartbeats(workspace) {
				marked = append(marked, workspace)
			}
		}
		if !slices.Equal(marked, c.Marked) {
			t.Errorf("%s: marks %v, Python %v", c.Name, marked, c.Marked)
		}
		if len(marked) > 0 && len(marked) < len(file.Asked) {
			some++
		}
	}
	if accepted != 7 || refused != 14 || some != 5 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d mark some), %d refused, %d asked of: not the vectors' 7 (5), 14 and 102",
			accepted, some, refused, len(file.Asked))
	}
	// A policy without the heartbeat mark members parses as before.
	_, published := policyGolden(t)
	golden, err := ParseEdgePolicy(published)
	if err != nil {
		t.Fatal(err)
	}
	if golden.FastpathHeartbeatMarkWorkspaces != nil || golden.FastpathHeartbeatMarkPercent != nil {
		t.Fatalf("golden policy unexpectedly carries heartbeat marks: %+v", golden)
	}
	for _, workspace := range file.Asked {
		if golden.MarksHeartbeats(workspace) {
			t.Errorf("golden policy MarksHeartbeats(%q) = true, want false", workspace)
		}
	}
}

// allGolden is the all-mode golden pair (scripts/fastpath/edge_policy_vectors.py
// writes edge_policy_all_v1.{body,manifest}.json;
// tests/test_edge_policy_publish.py holds Python to the same files): the
// golden body with fastpath_pilot_all, fastpath_pilot_exclude and the
// explicit list emptied, signed by the same TEST key.
func allGolden(t *testing.T) (manifestFile, []byte) {
	t.Helper()
	var m manifestFile
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_all_v1.manifest.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&m); err != nil {
		t.Fatal(err)
	}
	return m, testdata(t, "edge_policy_all_v1.body.json")
}

// TestTheAllModeGoldenPolicyVerifies (docs/design/fast-admission-widening.md
// section 6.3): Go reads the members Python will publish before it
// publishes them, so the all-mode golden pair verifies, PilotAll is true and
// Covers is every workspace but the exclude list's; every other field is
// the golden body's, which reads as the explicit list.
func TestTheAllModeGoldenPolicyVerifies(t *testing.T) {
	m, raw := allGolden(t)
	if !m.TestKey || m.Kid != TestKID || m.Generator != "scripts/fastpath/edge_policy_vectors.py" {
		t.Fatalf("the all-mode golden policy must be signed by the named test key, not %+v", m)
	}
	p, _, err := VerifyEdgePolicy(m.JWS, []TrustedKey{goldenKey(t, m)}, raw, policyOptions(m, policyIssuedAt))
	if err != nil {
		t.Fatal(err)
	}
	exclude := []string{"ws-synthetic-excluded-a", "ws-synthetic-excluded-b"}
	if !p.PilotAll() || p.FastpathPilotExclude == nil || !slices.Equal(*p.FastpathPilotExclude, exclude) ||
		len(p.FastpathPilotWorkspaces) != 0 || !p.CoversAny() {
		t.Fatalf("all mode: %+v", p)
	}
	for workspace, want := range map[string]bool{"ws-synthetic-excluded-a": false, "ws-synthetic-excluded-b": false,
		"ws-synthetic-pilot-1": true, "ws-any-other": true} {
		if p.Covers(workspace) != want {
			t.Errorf("all mode covers %s: %v, want %v", workspace, !want, want)
		}
	}
	_, published := policyGolden(t)
	golden, err := ParseEdgePolicy(published)
	if err != nil {
		t.Fatal(err)
	}
	if golden.PilotAll() || golden.FastpathPilotAll != nil || golden.FastpathPilotExclude != nil ||
		!golden.Covers("ws-synthetic-pilot-1") || golden.Covers("ws-any-other") {
		t.Fatalf("the golden body reads as the explicit list: %+v", golden)
	}
	p.FastpathPilotAll, p.FastpathPilotExclude, p.FastpathPilotWorkspaces = nil, nil, golden.FastpathPilotWorkspaces
	if a, b := canonical(p), canonical(golden); !bytes.Equal(a, b) {
		t.Fatalf("all mode changed another field:\n%s\n%s", a, b)
	}
	// The golden manifest does not bind the all-mode body.
	gm, _ := policyGolden(t)
	if _, _, err := VerifyEdgePolicy(gm.JWS, []TrustedKey{goldenKey(t, gm)}, raw, policyOptions(gm, policyIssuedAt)); reason(err) != "manifest binding" {
		t.Fatalf("the golden manifest over the all-mode body: %v", err)
	}
}

// allMembers matches the all-mode members, whatever their values, so the
// tests splice their own in.
var allMembers = []*regexp.Regexp{
	regexp.MustCompile(`"fastpath_pilot_all":[^,]*,`),
	regexp.MustCompile(`"fastpath_pilot_exclude":(\[[^\]]*\]|[^,]*),`),
}

// withAllMembers is the all-mode golden body with fastpath_pilot_all set to
// all and fastpath_pilot_exclude to exclude (raw JSON each, "" removes it),
// each in its canonical place, and the explicit list set to pilots.
func withAllMembers(t *testing.T, raw []byte, all, exclude, pilots string) []byte {
	t.Helper()
	out := raw
	for _, member := range allMembers {
		if len(member.FindAll(out, -1)) != 1 {
			t.Fatalf("the all-mode golden body has no single %s", member)
		}
		out = member.ReplaceAll(out, nil)
	}
	splice := func(before, name, value string) {
		if value == "" {
			return
		}
		at := []byte(`"` + before + `":`)
		if bytes.Count(out, at) != 1 {
			t.Fatalf("the body has no single %s", before)
		}
		out = bytes.Replace(out, at, append([]byte(`"`+name+`":`+value+`,`), at...), 1)
	}
	splice("fastpath_pilot_enabled", "fastpath_pilot_all", all)
	splice("fastpath_pilot_regions", "fastpath_pilot_exclude", exclude)
	from := []byte(`"fastpath_pilot_workspaces":[]`)
	if bytes.Count(out, from) != 1 {
		t.Fatal("the all-mode golden body has no single empty fastpath_pilot_workspaces")
	}
	return bytes.Replace(out, from, []byte(`"fastpath_pilot_workspaces":`+pilots), 1)
}

// excludeOf is n synthetic workspace ids, sorted, as a JSON array.
func excludeOf(n int) string {
	ids := make([]string, n)
	for i := range ids {
		ids[i] = fmt.Sprintf(`"ws-synthetic-x%02d"`, i)
	}
	return "[" + strings.Join(ids, ",") + "]"
}

// TestTheAllModeMembersAreOptional, the parser vectors of
// docs/design/fast-admission-widening.md section 11 (PR 3): both absent is
// the explicit list (the golden body today); fastpath_pilot_all only as
// true, with fastpath_pilot_exclude, sorted, unique, 0 to 64 workspace ids,
// and the explicit list empty. false, null, an exclude list without all,
// all without one, an unsorted or repeated list, 65 entries, an id out of
// form, an explicit list beside all and a member out of canonical order are
// refused, as Python's parse_edge_policy refuses them
// (test_the_all_mode_members_are_strict).
func TestTheAllModeMembersAreOptional(t *testing.T) {
	_, raw := allGolden(t)
	absent := withAllMembers(t, raw, "", "", `["ws-synthetic-pilot-1","ws-synthetic-pilot-2"]`)
	p, err := ParseEdgePolicy(absent)
	if err != nil || p.PilotAll() || p.FastpathPilotAll != nil || p.FastpathPilotExclude != nil {
		t.Fatalf("absent members: %v, %+v", err, p)
	}
	if !p.Covers("ws-synthetic-pilot-1") || p.Covers("ws-any-other") || !p.CoversAny() {
		t.Fatalf("absent members read as the explicit list: %+v", p)
	}
	nobody := withAllMembers(t, raw, "", "", `[]`)
	if p, err := ParseEdgePolicy(nobody); err != nil || p.CoversAny() || p.Covers("ws-synthetic-pilot-1") {
		t.Fatalf("an empty explicit list covers nobody: %v, %+v", err, p)
	}
	for name, exclude := range map[string]string{"none excluded": `[]`, "one": `["ws-a"]`, "64": excludeOf(64)} {
		got, err := ParseEdgePolicy(withAllMembers(t, raw, "true", exclude, `[]`))
		if err != nil || !got.PilotAll() || !got.CoversAny() || !got.Covers("ws-synthetic-pilot-1") {
			t.Errorf("%s: %v, %+v", name, err, got)
		}
		if name == "one" && got != nil && got.Covers("ws-a") {
			t.Errorf("%s: covers the workspace it excludes", name)
		}
	}
	for _, v := range []struct{ name, all, exclude, pilots string }{
		{"false", "false", `[]`, `[]`},
		{"false, no list", "false", "", `[]`},
		{"null", "null", `[]`, `[]`},
		{"null, no list", "null", "", `[]`},
		{"an integer", "1", `[]`, `[]`},
		{"a string", `"true"`, `[]`, `[]`},
		{"an exclude list without all", "", `["ws-a"]`, `[]`},
		{"an empty exclude list without all", "", `[]`, `[]`},
		{"a null exclude list", "true", "null", `[]`},
		{"all without an exclude list", "true", "", `[]`},
		{"unsorted", "true", `["ws-b","ws-a"]`, `[]`},
		{"duplicated", "true", `["ws-a","ws-a"]`, `[]`},
		{"65 entries", "true", excludeOf(65), `[]`},
		{"an id out of form", "true", `["ws a"]`, `[]`},
		{"the wildcard", "true", `["*"]`, `[]`},
		{"an explicit list beside all", "true", `[]`, `["ws-synthetic-pilot-1"]`},
		{"an exclude list of objects", "true", `[{"id":"ws-a"}]`, `[]`},
	} {
		if got, err := ParseEdgePolicy(withAllMembers(t, raw, v.all, v.exclude, v.pilots)); err == nil {
			t.Errorf("%s: accepted as %+v", v.name, got)
		}
	}
	// Out of canonical order: fastpath_pilot_all after fastpath_pilot_enabled.
	misplaced := bytes.Replace(withAllMembers(t, raw, "", `[]`, `[]`), []byte(`"fastpath_pilot_regions":`),
		[]byte(`"fastpath_pilot_all":true,"fastpath_pilot_regions":`), 1)
	if _, err := ParseEdgePolicy(misplaced); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("a misplaced member: %v", err)
	}
	// The positive control for the refusals: the same splice, as published,
	// is the golden body's own bytes.
	if got := withAllMembers(t, raw, "true", `["ws-synthetic-excluded-a","ws-synthetic-excluded-b"]`, `[]`); !bytes.Equal(got, raw) {
		t.Fatalf("the splice does not rebuild the golden body:\n%s\n%s", got, raw)
	}
}

func TestHostedDecidePolicyVectors(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_policy_hosted_decide_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Name, Body             string
			Accept, Hosted, Decide bool
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	for _, c := range f.Cases {
		t.Run(c.Name, func(t *testing.T) {
			p, err := ParseEdgePolicy([]byte(c.Body))
			if (err == nil) != c.Accept {
				t.Fatalf("accept=%v, error=%v", c.Accept, err)
			}
			if c.Accept && (p.HostedDecide() != c.Hosted || p.AsyncSettle.SupportsDecide() != c.Decide) {
				t.Fatal("policy permissions differ")
			}
		})
	}
}

// TestImageInputPolicyVectors reads async_settle.image_input as Python's
// publisher writes it, and refuses it spelled any other way.
func TestImageInputPolicyVectors(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "edge_policy_image_input_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Name, Body string
			Accept     bool
			ImageInput bool `json:"image_input"`
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	said := map[bool]int{}
	for _, c := range f.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Fatalf("%s: accept=%v, error=%v", c.Name, c.Accept, err)
		}
		if c.Accept {
			said[c.ImageInput]++
			if p.AsyncSettle.TakesImages() != c.ImageInput {
				t.Errorf("%s: takes images %v", c.Name, p.AsyncSettle.TakesImages())
			}
		}
	}
	if said[true] != 1 || said[false] != 1 || len(f.Cases) < 6 {
		t.Fatalf("the vectors: %v of %d", said, len(f.Cases))
	}
	if (*AsyncSettle)(nil).TakesImages() {
		t.Error("a policy without async_settle takes images")
	}
}

// TestAsyncSettleTakesSettles verifies TakesSettles against Python's
// async_settle_pilot_allows rule and documents its difference from Admits and
// AdmitsLeased: nil-safe, respects admission_excluded_workspaces, and does not
// narrow by edge_leased or overlap_workspaces.
func TestAsyncSettleTakesSettles(t *testing.T) {
	var absent *AsyncSettle
	if absent.TakesSettles("ws_a") {
		t.Fatal("nil AsyncSettle must not take settles")
	}
	off := &AsyncSettle{AdmissionEnabled: false}
	if off.TakesSettles("ws_a") {
		t.Fatal("admission off must not take settles")
	}
	on := true
	pilots := []string{"ws_a", "ws_b"}
	excluded := []string{"ws_b"}
	overlap := []string{"ws_a"}
	a := &AsyncSettle{
		AdmissionEnabled:            true,
		AdmissionWorkspaces:         &pilots,
		AdmissionExcludedWorkspaces: &excluded,
		EdgeLeased:                  &on,
		OverlapWorkspaces:           &overlap,
	}
	for ws, want := range map[string]bool{"ws_a": true, "ws_b": false, "ws_c": false} {
		if got := a.TakesSettles(ws); got != want {
			t.Errorf("with pilots and excluded: TakesSettles(%q) = %v, want %v", ws, got, want)
		}
	}
	// With admission_workspaces absent and edge_leased on, a covered workspace
	// outside overlap_workspaces is still accepted by TakesSettles (Python's
	// async_settle_pilot_allows), whereas AdmitsLeased refuses it.
	allLeased := &AsyncSettle{
		AdmissionEnabled:            true,
		AdmissionExcludedWorkspaces: &excluded,
		EdgeLeased:                  &on,
		OverlapWorkspaces:           &overlap,
	}
	if !allLeased.TakesSettles("ws_any") || allLeased.AdmitsLeased("ws_any") {
		t.Fatal("TakesSettles must not narrow by edge_leased or overlap_workspaces")
	}
	if allLeased.TakesSettles("ws_b") {
		t.Fatal("TakesSettles must exclude admission_excluded_workspaces")
	}
}

// TestTheEdgeSettlesMemberVectors holds Go's EdgePolicy.SettleRules,
// EdgePolicy.AnswersSettles and ParseEdgePolicy to
// fastpath/testdata/edge_policy_settles_v1.json (written by
// scripts/fastpath/edge_policy_vectors.py).
func TestTheEdgeSettlesMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name        string   `json:"name"`
			Body        string   `json:"body"`
			Accept      bool     `json:"accept"`
			Present     bool     `json:"present"`
			DecideRoute bool     `json:"decide_route"`
			Answered    []string `json:"answered"`
		} `json:"cases"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_settles_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, present, decide, some := 0, 0, 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		encoded, err := json.Marshal(p)
		var generic any
		dec := json.NewDecoder(bytes.NewReader(encoded))
		dec.UseNumber()
		if err != nil || dec.Decode(&generic) != nil || !bytes.Equal(canonical(generic), []byte(c.Body)) {
			t.Errorf("%s: does not round trip to canonical bytes", c.Name)
		}
		rules, ok := p.SettleRules()
		if ok != c.Present || (rules != nil) != c.Present {
			t.Errorf("%s: SettleRules ok=%v rules=%v, want present=%v", c.Name, ok, rules != nil, c.Present)
			continue
		}
		gotDecide := rules != nil && rules.DecideRoute != nil && *rules.DecideRoute
		if gotDecide != c.DecideRoute {
			t.Errorf("%s: decide_route %v, want %v", c.Name, gotDecide, c.DecideRoute)
		}
		if c.Name == "publisher:decide:off:True" && p.AsyncSettle.SupportsDecide() {
			t.Errorf("%s: fastpath_edge_settles.decide_route must not imply async_settle.decide_route", c.Name)
		}
		if c.Name == "publisher:keys:4:dedup_sorted" {
			if rules.Epoch != 3 || rules.JournalRegion != "us-east4" || len(rules.Keys) != 4 {
				t.Errorf("%s: unexpected rules %+v", c.Name, rules)
			}
			wantKids := []string{"ticket-key-a", "ticket-key-b", "ticket-key-c", "ticket-key-d"}
			gotKids := []string{rules.Keys[0].Kid, rules.Keys[1].Kid, rules.Keys[2].Kid, rules.Keys[3].Kid}
			if !slices.Equal(gotKids, wantKids) {
				t.Errorf("%s: kids %v, want %v", c.Name, gotKids, wantKids)
			}
		}
		answered := []string{}
		for _, ws := range file.Asked {
			if p.AnswersSettles(ws) {
				answered = append(answered, ws)
			}
		}
		if !slices.Equal(answered, c.Answered) {
			t.Errorf("%s: answers %v, Python %v", c.Name, answered, c.Answered)
		}
		if c.Present {
			present++
		}
		if gotDecide {
			decide++
		}
		if len(answered) > 0 && len(answered) < len(file.Asked) {
			some++
		}
	}
	if accepted != 19 || refused != 85 || present != 14 || decide != 2 || some != 6 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d present, %d decide, %d partial), %d refused, %d asked: want 19 (14, 2, 6), 85, 102",
			accepted, present, decide, some, refused, len(file.Asked))
	}
}

// TestEdgeSettlesVerifyAndCanonicalOrder checks nil receivers, signed manifest
// verification, absent async_settle refusal, max bounds, and canonical key
// ordering for fastpath_edge_settles.
func TestEdgeSettlesVerifyAndCanonicalOrder(t *testing.T) {
	var nilPolicy *EdgePolicy
	if rules, ok := nilPolicy.SettleRules(); ok || rules != nil || nilPolicy.AnswersSettles("ws-1") {
		t.Fatal("nil EdgePolicy must have no settle rules and answer no settles")
	}
	m, goldenRaw := policyGolden(t)
	golden, err := ParseEdgePolicy(goldenRaw)
	if err != nil {
		t.Fatal(err)
	}
	if rules, ok := golden.SettleRules(); ok || rules != nil || golden.AnswersSettles("ws-synthetic-pilot-1") {
		t.Fatal("golden body without fastpath_edge_settles must have no settle rules")
	}
	var file struct {
		Cases []struct {
			Name string `json:"name"`
			Body string `json:"body"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(testdata(t, "edge_policy_settles_v1.json"), &file); err != nil {
		t.Fatal(err)
	}
	var sample []byte
	for _, c := range file.Cases {
		if c.Name == "publisher:answers:ws-synthetic-pilot-1:10" {
			sample = []byte(c.Body)
			break
		}
	}
	if len(sample) == 0 {
		t.Fatal("sample case not found")
	}
	// Signed manifest verification succeeds with fastpath_edge_settles present.
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(
		s.signPolicy(t, sample), []TrustedKey{goldenKey(t, m)}, sample, policyOptions(m, policyIssuedAt),
	)
	if err != nil {
		t.Fatalf("signed body with fastpath_edge_settles failed to verify: %v", err)
	}
	if rules, ok := verified.SettleRules(); !ok || rules.Epoch != 1 || !verified.AnswersSettles("ws-synthetic-pilot-1") {
		t.Fatalf("verified settle rules unexpected: %+v, %v", rules, ok)
	}
	// Absent async_settle beside fastpath_edge_settles is refused.
	noAsync := withoutAsyncSettle(t, sample)
	if _, err := ParseEdgePolicy(noAsync); err == nil {
		t.Fatal("fastpath_edge_settles without async_settle was accepted")
	}
	// Out-of-canonical-order at top level, inside fastpath_edge_settles, and inside keys[0].
	var doc map[string]any
	dec := json.NewDecoder(bytes.NewReader(sample))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		t.Fatal(err)
	}
	esRaw, err := json.Marshal(doc["fastpath_edge_settles"])
	if err != nil {
		t.Fatal(err)
	}
	withoutES := bytes.Replace(sample, append([]byte(`"fastpath_edge_settles":`), append(esRaw, ',')...), nil, 1)
	if bytes.Equal(withoutES, sample) {
		t.Fatal("failed to splice out fastpath_edge_settles")
	}
	misplacedTop := bytes.Replace(withoutES, []byte(`"fastpath_pilot_regions":`),
		append([]byte(`"fastpath_edge_settles":`), append(esRaw, []byte(`,"fastpath_pilot_regions":`)...)...), 1)
	if _, err := ParseEdgePolicy(misplacedTop); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("misplaced top-level fastpath_edge_settles: %v", err)
	}
	misplacedInner := bytes.Replace(sample,
		[]byte(`"answer_percent":10,"answer_workspaces":["ws-synthetic-pilot-1"],"epoch":1`),
		[]byte(`"epoch":1,"answer_percent":10,"answer_workspaces":["ws-synthetic-pilot-1"]`), 1)
	if bytes.Equal(misplacedInner, sample) {
		t.Fatal("inner mutation did not apply")
	}
	if _, err := ParseEdgePolicy(misplacedInner); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("misplaced inner field: %v", err)
	}
	misplacedKey := bytes.Replace(sample,
		[]byte(`"aud":"router-settlement","iss":"https://api.trustedrouter.com","kid":"ticket-key-a"`),
		[]byte(`"kid":"ticket-key-a","aud":"router-settlement","iss":"https://api.trustedrouter.com"`), 1)
	if bytes.Equal(misplacedKey, sample) {
		t.Fatal("key mutation did not apply")
	}
	if _, err := ParseEdgePolicy(misplacedKey); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("misplaced key field: %v", err)
	}
	// Max bounds accepted: int64 max epoch and 512-byte identity fields.
	longID := strings.Repeat("a", 512)
	maxDoc := map[string]any{}
	dec2 := json.NewDecoder(bytes.NewReader(sample))
	dec2.UseNumber()
	if err := dec2.Decode(&maxDoc); err != nil {
		t.Fatal(err)
	}
	es := maxDoc["fastpath_edge_settles"].(map[string]any)
	es["epoch"] = json.Number("9223372036854775807")
	es["journal_region"] = longID
	key0 := es["keys"].([]any)[0].(map[string]any)
	key0["aud"] = longID
	key0["iss"] = longID
	key0["kid"] = longID
	maxBody := canonical(maxDoc)
	parsedMax, err := ParseEdgePolicy(maxBody)
	if err != nil {
		t.Fatalf("max-bound fastpath_edge_settles refused: %v", err)
	}
	if rules, ok := parsedMax.SettleRules(); !ok || rules.Epoch != 1<<63-1 || rules.JournalRegion != longID {
		t.Fatalf("max-bound parsed values wrong: %+v", rules)
	}
}

// TestTheEdgeHeartbeatsMemberVectors holds Go's EdgePolicy.HeartbeatRules,
// EdgePolicy.AnswersHeartbeats and ParseEdgePolicy to
// fastpath/testdata/edge_policy_heartbeats_v1.json (written by
// scripts/fastpath/edge_policy_vectors.py).
func TestTheEdgeHeartbeatsMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name     string   `json:"name"`
			Body     string   `json:"body"`
			Accept   bool     `json:"accept"`
			Present  bool     `json:"present"`
			Answered []string `json:"answered"`
		} `json:"cases"`
		Shares json.RawMessage `json:"shares"`
		Steps  json.RawMessage `json:"steps"`
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_heartbeats_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, present, some := 0, 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		encoded, err := json.Marshal(p)
		var generic any
		dec := json.NewDecoder(bytes.NewReader(encoded))
		dec.UseNumber()
		if err != nil || dec.Decode(&generic) != nil || !bytes.Equal(canonical(generic), []byte(c.Body)) {
			t.Errorf("%s: does not round trip to canonical bytes", c.Name)
		}
		rules, ok := p.HeartbeatRules()
		if ok != c.Present || (rules != nil) != c.Present {
			t.Errorf("%s: HeartbeatRules ok=%v rules=%v, want present=%v", c.Name, ok, rules != nil, c.Present)
			continue
		}
		answered := []string{}
		for _, ws := range file.Asked {
			if p.AnswersHeartbeats(ws) {
				answered = append(answered, ws)
			}
		}
		if !slices.Equal(answered, c.Answered) {
			t.Errorf("%s: answers %v, Python %v", c.Name, answered, c.Answered)
		}
		if c.Present {
			present++
		}
		if len(answered) > 0 && len(answered) < len(file.Asked) {
			some++
		}
	}
	if accepted != 9 || refused != 27 || present != 8 || some != 5 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d present, %d partial), %d refused, %d asked: want 9 (8, 5), 27, 102",
			accepted, present, some, refused, len(file.Asked))
	}
}

// TestEdgeHeartbeatsVerifyAndCanonicalOrder checks nil receivers, signed
// manifest verification, canonical key ordering, and dormancy on the golden
// policy for fastpath_edge_heartbeats.
func TestEdgeHeartbeatsVerifyAndCanonicalOrder(t *testing.T) {
	var nilPolicy *EdgePolicy
	if rules, ok := nilPolicy.HeartbeatRules(); ok || rules != nil || nilPolicy.AnswersHeartbeats("ws-1") {
		t.Fatal("nil EdgePolicy must have no heartbeat rules and answer no heartbeats")
	}
	m, goldenRaw := policyGolden(t)
	golden, err := ParseEdgePolicy(goldenRaw)
	if err != nil {
		t.Fatal(err)
	}
	if rules, ok := golden.HeartbeatRules(); ok || rules != nil || golden.AnswersHeartbeats("ws-synthetic-pilot-1") {
		t.Fatal("golden body without fastpath_edge_heartbeats must have no heartbeat rules")
	}
	var file struct {
		Cases []struct {
			Name string `json:"name"`
			Body string `json:"body"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(testdata(t, "edge_policy_heartbeats_v1.json"), &file); err != nil {
		t.Fatal(err)
	}
	var sample []byte
	for _, c := range file.Cases {
		if c.Name == "publisher:answers:ws-synthetic-pilot-1:10" {
			sample = []byte(c.Body)
			break
		}
	}
	if len(sample) == 0 {
		t.Fatal("sample case not found")
	}
	s := testKeySigner(t, m)
	verified, _, err := VerifyEdgePolicy(
		s.signPolicy(t, sample), []TrustedKey{goldenKey(t, m)}, sample, policyOptions(m, policyIssuedAt),
	)
	if err != nil {
		t.Fatalf("signed body with fastpath_edge_heartbeats failed to verify: %v", err)
	}
	if rules, ok := verified.HeartbeatRules(); !ok || rules == nil || !verified.AnswersHeartbeats("ws-synthetic-pilot-1") {
		t.Fatalf("verified heartbeat rules unexpected: %+v, %v", rules, ok)
	}
	// Out-of-canonical-order at top level and inside fastpath_edge_heartbeats.
	var doc map[string]any
	dec := json.NewDecoder(bytes.NewReader(sample))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		t.Fatal(err)
	}
	hbRaw, err := json.Marshal(doc["fastpath_edge_heartbeats"])
	if err != nil {
		t.Fatal(err)
	}
	withoutHB := bytes.Replace(sample, append([]byte(`"fastpath_edge_heartbeats":`), append(hbRaw, ',')...), nil, 1)
	if bytes.Equal(withoutHB, sample) {
		t.Fatal("failed to splice out fastpath_edge_heartbeats")
	}
	misplacedTop := bytes.Replace(withoutHB, []byte(`"fastpath_pilot_regions":`),
		append([]byte(`"fastpath_edge_heartbeats":`), append(hbRaw, []byte(`,"fastpath_pilot_regions":`)...)...), 1)
	if _, err := ParseEdgePolicy(misplacedTop); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("misplaced top-level fastpath_edge_heartbeats: %v", err)
	}
	misplacedInner := bytes.Replace(sample,
		[]byte(`"answer_percent":10,"answer_workspaces":["ws-synthetic-pilot-1"]`),
		[]byte(`"answer_workspaces":["ws-synthetic-pilot-1"],"answer_percent":10`), 1)
	if bytes.Equal(misplacedInner, sample) {
		t.Fatal("inner mutation did not apply")
	}
	if _, err := ParseEdgePolicy(misplacedInner); err == nil || !strings.Contains(err.Error(), "canonical") {
		t.Errorf("misplaced inner field: %v", err)
	}
}

// TestTheNotStreamingMemberVectors holds Go's EdgePolicy.FreezesNotStreaming,
// EdgePolicy.AnswersNotStreamingSettles and ParseEdgePolicy to
// fastpath/testdata/edge_policy_not_streaming_v1.json (written by
// scripts/fastpath/edge_policy_vectors.py).
func TestTheNotStreamingMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name                string   `json:"name"`
			Body                string   `json:"body"`
			Accept              bool     `json:"accept"`
			Freezes             []string `json:"freezes"`
			AnswersNotStreaming bool     `json:"answers_not_streaming"`
		} `json:"cases"`
		Shares json.RawMessage `json:"shares"` // package marks's
		Steps  json.RawMessage `json:"steps"`  // package marks's
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_not_streaming_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, partial, answeredOn := 0, 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		encoded, err := json.Marshal(p)
		var generic any
		dec := json.NewDecoder(bytes.NewReader(encoded))
		dec.UseNumber()
		if err != nil || dec.Decode(&generic) != nil || !bytes.Equal(canonical(generic), []byte(c.Body)) {
			t.Errorf("%s: does not round trip to canonical bytes", c.Name)
		}
		freezes := []string{}
		for _, ws := range file.Asked {
			if p.FreezesNotStreaming(ws) {
				freezes = append(freezes, ws)
			}
		}
		if !slices.Equal(freezes, c.Freezes) {
			t.Errorf("%s: freezes %v, Python %v", c.Name, freezes, c.Freezes)
		}
		if p.AnswersNotStreamingSettles() != c.AnswersNotStreaming {
			t.Errorf("%s: AnswersNotStreamingSettles %v, want %v", c.Name, p.AnswersNotStreamingSettles(), c.AnswersNotStreaming)
		}
		if len(freezes) > 0 && len(freezes) < len(file.Asked) {
			partial++
		}
		if c.AnswersNotStreaming {
			answeredOn++
		}
	}
	if accepted != 11 || refused != 21 || partial != 3 || answeredOn != 2 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d partial, %d answeredOn), %d refused, %d asked: want 11 (3, 2), 21, 102",
			accepted, partial, answeredOn, refused, len(file.Asked))
	}
	var nilPolicy *EdgePolicy
	if nilPolicy.FreezesNotStreaming("ws-1") || nilPolicy.AnswersNotStreamingSettles() {
		t.Fatal("nil EdgePolicy must neither freeze nor answer non-streaming settles")
	}
	_, published := policyGolden(t)
	golden, err := ParseEdgePolicy(published)
	if err != nil {
		t.Fatal(err)
	}
	if golden.FastpathNotStreamingPercent != nil || golden.FastpathEdgeSettleNotStreaming != nil ||
		golden.FreezesNotStreaming("ws-synthetic-pilot-1") || golden.AnswersNotStreamingSettles() {
		t.Fatalf("golden body must not freeze or answer non-streaming settles: %+v", golden)
	}
}

// TestTheMessagesMemberVectors holds Go's EdgePolicy.FreezesMessages,
// EdgePolicy.AnswersMessagesSettles and ParseEdgePolicy to
// fastpath/testdata/edge_policy_messages_v1.json (written by
// scripts/fastpath/edge_policy_vectors.py).
func TestTheMessagesMemberVectors(t *testing.T) {
	var file struct {
		Generator string   `json:"generator"`
		Asked     []string `json:"asked"`
		Cases     []struct {
			Name            string   `json:"name"`
			Body            string   `json:"body"`
			Accept          bool     `json:"accept"`
			Freezes         []string `json:"freezes"`
			AnswersMessages bool     `json:"answers_messages"`
		} `json:"cases"`
		Shares json.RawMessage `json:"shares"` // package marks's
		Steps  json.RawMessage `json:"steps"`  // package marks's
	}
	decoder := json.NewDecoder(bytes.NewReader(testdata(t, "edge_policy_messages_v1.json")))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&file); err != nil {
		t.Fatal(err)
	}
	accepted, refused, partial, answeredOn := 0, 0, 0, 0
	for _, c := range file.Cases {
		p, err := ParseEdgePolicy([]byte(c.Body))
		if (err == nil) != c.Accept {
			t.Errorf("%s: accepted %v, Python's %v (%v)", c.Name, err == nil, c.Accept, err)
			continue
		}
		if err != nil {
			refused++
			continue
		}
		accepted++
		encoded, err := json.Marshal(p)
		var generic any
		dec := json.NewDecoder(bytes.NewReader(encoded))
		dec.UseNumber()
		if err != nil || dec.Decode(&generic) != nil || !bytes.Equal(canonical(generic), []byte(c.Body)) {
			t.Errorf("%s: does not round trip to canonical bytes", c.Name)
		}
		freezes := []string{}
		for _, ws := range file.Asked {
			if p.FreezesMessages(ws) {
				freezes = append(freezes, ws)
			}
		}
		if !slices.Equal(freezes, c.Freezes) {
			t.Errorf("%s: freezes %v, Python %v", c.Name, freezes, c.Freezes)
		}
		if p.AnswersMessagesSettles() != c.AnswersMessages {
			t.Errorf("%s: AnswersMessagesSettles %v, want %v", c.Name, p.AnswersMessagesSettles(), c.AnswersMessages)
		}
		if len(freezes) > 0 && len(freezes) < len(file.Asked) {
			partial++
		}
		if c.AnswersMessages {
			answeredOn++
		}
	}
	if accepted != 12 || refused != 21 || partial != 3 || answeredOn != 3 || len(file.Asked) != 102 {
		t.Fatalf("%d accepted (%d partial, %d answeredOn), %d refused, %d asked: want 12 (3, 3), 21, 102",
			accepted, partial, answeredOn, refused, len(file.Asked))
	}
	var nilPolicy *EdgePolicy
	if nilPolicy.FreezesMessages("ws-1") || nilPolicy.AnswersMessagesSettles() {
		t.Fatal("nil EdgePolicy must neither freeze nor answer messages settles")
	}
	_, published := policyGolden(t)
	golden, err := ParseEdgePolicy(published)
	if err != nil {
		t.Fatal(err)
	}
	if golden.FastpathMessagesPercent != nil || golden.FastpathEdgeSettleMessages != nil ||
		golden.FreezesMessages("ws-synthetic-pilot-1") || golden.AnswersMessagesSettles() {
		t.Fatalf("golden body must not freeze or answer messages settles: %+v", golden)
	}
}
