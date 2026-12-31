package asyncsettle

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

type vectorKey struct {
	Kid       string `json:"kid"`
	PublicKey string `json:"public_key"`
	Issuer    string `json:"issuer"`
	Audience  string `json:"audience"`
}

type vectorRules struct {
	Keys          []vectorKey `json:"keys"`
	JournalRegion string      `json:"journal_region"`
	Epoch         int64       `json:"epoch"`
	Decide        bool        `json:"decide"`
}

type vectorSettle struct {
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

type vectorCase struct {
	Name    string        `json:"name"`
	Body    *string       `json:"body"`
	BodyB64 *string       `json:"body_b64"`
	Rules   vectorRules   `json:"rules"`
	Now     int64         `json:"now"`
	Settle  *vectorSettle `json:"settle"`
	Refused string        `json:"refused"`
}

var pythonCheckToReason = map[string]Reason{
	"":                 ReasonNone,
	"parse":            ReasonBody,
	"ticket_form":      ReasonTicketForm,
	"ticket_signature": ReasonTicketSig,
	"ticket_claims":    ReasonTicketClaims,
	"ticket_audience":  ReasonAudience,
	"refund":           ReasonRefund,
	"ticket_binding":   ReasonTicketBinding,
	"snapshot_hash":    ReasonSnapshotHash,
	"exclusion":        ReasonExcluded,
	"decide_off":       ReasonDecideOff,
	"price":            ReasonPrice,
	"usage":            ReasonUsage,
	"ticket_expired":   ReasonExpired,
	"ticket_epoch":     ReasonEpoch,
	"journal_region":   ReasonJournalRegion,
}

func loadVectors(t testing.TB) []vectorCase {
	t.Helper()
	path := filepath.Join("..", "..", "testdata", "async_settle_bodies_v1.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cases []vectorCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("empty vector file")
	}
	return cases
}

func (c vectorCase) rawBody(t testing.TB) []byte {
	t.Helper()
	if (c.Body == nil) == (c.BodyB64 == nil) {
		t.Fatalf("%s: expected exactly one of body and body_b64", c.Name)
	}
	if c.Body != nil {
		return []byte(*c.Body)
	}
	raw, err := base64.StdEncoding.DecodeString(*c.BodyB64)
	if err != nil {
		t.Fatalf("%s: bad body_b64: %v", c.Name, err)
	}
	return raw
}

func (r vectorRules) toRules() Rules {
	keys := make([]Key, len(r.Keys))
	for i, k := range r.Keys {
		keys[i] = Key(k)
	}
	return Rules{
		Keys:          keys,
		JournalRegion: r.JournalRegion,
		Epoch:         r.Epoch,
		Decide:        r.Decide,
	}
}

func (s vectorSettle) toSettle() Settle {
	return Settle{
		AuthorizationID: s.AuthorizationID,
		GenerationID:    s.GenerationID,
		WorkspaceID:     s.WorkspaceID,
		KeyHash:         s.KeyHash,
		ReservationID:   s.ReservationID,
		InvocationNonce: s.InvocationNonce,
		Endpoint:        s.Endpoint,
		Model:           s.Model,
		Provider:        s.Provider,
		RouteType:       s.RouteType,
		Streamed:        s.Streamed,
		Usage:           s.Usage,
		Charge:          s.Charge,
		PayloadHash:     s.PayloadHash,
		Expires:         s.Expires,
		Activity:        activityOf(s.Activity),
	}
}

func vectorNamed(t testing.TB, name string) vectorCase {
	t.Helper()
	for _, tc := range loadVectors(t) {
		if tc.Name == name {
			return tc
		}
	}
	t.Fatalf("missing vector case %q", name)
	return vectorCase{}
}

func TestReadVectors(t *testing.T) {
	cases := loadVectors(t)
	seenReasons := map[Reason]int{}
	for _, tc := range cases {
		tc := tc
		t.Run(tc.Name, func(t *testing.T) {
			wantReason, ok := pythonCheckToReason[tc.Refused]
			if !ok {
				t.Fatalf("unknown Python refusal %q", tc.Refused)
			}
			body := tc.rawBody(t)
			got, reason := Read(body, tc.Rules.toRules(), tc.Now)
			if reason != wantReason {
				t.Fatalf("reason = %q, want %q (settle=%+v)", reason, wantReason, got)
			}
			if wantReason == ReasonNone {
				if got == nil || tc.Settle == nil {
					t.Fatalf("expected non-nil settle, got=%+v want=%+v", got, tc.Settle)
				}
				want := tc.Settle.toSettle()
				if !reflect.DeepEqual(*got, want) {
					t.Fatalf("settle mismatch:\ngot:  %+v\nwant: %+v", *got, want)
				}
				// Verify ValidateEnvelope agrees on every accepted body.
				outer, ok := parseOuter(body)
				if !ok {
					t.Fatal("accepted body did not re-parse")
				}
				snap, err := billingv1.ParseSnapshot(outer.snapshot)
				if err != nil {
					t.Fatal(err)
				}
				env, err := billingv1.ParseEnvelope(outer.terminal)
				if err != nil {
					t.Fatal(err)
				}
				if err := billingv1.ValidateEnvelope(snap, env); err != nil {
					t.Fatalf("ValidateEnvelope disagreed with Read: %v", err)
				}
			} else if got != nil {
				t.Fatalf("expected nil settle on refusal %q, got %+v", reason, got)
			}
		})
		if wantReason, ok := pythonCheckToReason[tc.Refused]; ok {
			seenReasons[wantReason]++
		}
	}
	for check, reason := range pythonCheckToReason {
		if seenReasons[reason] == 0 {
			t.Errorf("reason %q (Python check %q) was not exercised by any vector", reason, check)
		}
	}
}

// directReasonTests lists every Reason that is not produced by any generated
// vector fixture, naming the Go test (and subtest) that covers it directly.
var directReasonTests = map[Reason]string{
	ReasonMonitors:       "TestOurMonitorsRowsAreTheRouters",
	ReasonNoProviderName: "TestComposeGoBoundaryRules/provider_display_name",
	ReasonUnrecordable:   "TestComposeGoBoundaryRules/unrecordable_settle_fields",
	ReasonRecordTooLarge: "TestComposeGoBoundaryRules/full_record_max_bytes_exact_boundary",
}

func declaredReasons(t *testing.T) map[Reason]string {
	t.Helper()
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "reason.go", nil, 0)
	if err != nil {
		t.Fatalf("parse reason.go: %v", err)
	}
	found := map[Reason]string{}
	for _, decl := range file.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok || gen.Tok != token.CONST {
			continue
		}
		for _, spec := range gen.Specs {
			vs, ok := spec.(*ast.ValueSpec)
			if !ok {
				continue
			}
			for i, ident := range vs.Names {
				if i >= len(vs.Values) {
					t.Fatalf("reason.go: const %s has no explicit value", ident.Name)
				}
				lit, ok := vs.Values[i].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					if call, ok := vs.Values[i].(*ast.CallExpr); ok && len(call.Args) == 1 {
						lit, ok = call.Args[0].(*ast.BasicLit)
					}
					if !ok || lit == nil || lit.Kind != token.STRING {
						t.Fatalf("reason.go: const %s is not a string literal", ident.Name)
					}
				}
				val, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatalf("reason.go: unquote %s: %v", ident.Name, err)
				}
				r := Reason(val)
				if prev, dup := found[r]; dup {
					t.Fatalf("reason.go: duplicate reason value %q for %s and %s", r, prev, ident.Name)
				}
				found[r] = ident.Name
			}
		}
	}
	if len(found) == 0 {
		t.Fatal("no Reason constants found in reason.go")
	}
	return found
}

func packageTestExists(t *testing.T, target string) bool {
	t.Helper()
	funcName, subtest, hasSub := strings.Cut(target, "/")
	if !strings.HasPrefix(funcName, "Test") {
		return false
	}
	matches, err := filepath.Glob("*_test.go")
	if err != nil {
		t.Fatalf("glob test files: %v", err)
	}
	fset := token.NewFileSet()
	for _, path := range matches {
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatalf("parse %s: %v", path, err)
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Recv != nil || fn.Name.Name != funcName || fn.Body == nil || !isTestingTFunc(fn) {
				continue
			}
			if !hasSub {
				return true
			}
			foundSub := false
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok || len(call.Args) < 2 {
					return true
				}
				sel, ok := call.Fun.(*ast.SelectorExpr)
				if !ok || sel.Sel.Name != "Run" {
					return true
				}
				lit, ok := call.Args[0].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					return true
				}
				name, err := strconv.Unquote(lit.Value)
				if err == nil && name == subtest {
					foundSub = true
					return false
				}
				return true
			})
			if foundSub {
				return true
			}
		}
	}
	return false
}

func isTestingTFunc(fn *ast.FuncDecl) bool {
	if fn.Type.Params == nil || len(fn.Type.Params.List) != 1 || fn.Type.Results != nil {
		return false
	}
	param := fn.Type.Params.List[0]
	if len(param.Names) > 1 {
		return false
	}
	star, ok := param.Type.(*ast.StarExpr)
	if !ok {
		return false
	}
	sel, ok := star.X.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	pkg, ok := sel.X.(*ast.Ident)
	return ok && pkg.Name == "testing" && sel.Sel.Name == "T"
}

func TestDeclaredReasonsCovered(t *testing.T) {
	declared := declaredReasons(t)
	coveredByVectors := map[Reason]bool{}

	for _, tc := range loadVectors(t) {
		r, ok := pythonCheckToReason[tc.Refused]
		if !ok {
			t.Fatalf("unknown Python check %q in async_settle_bodies_v1.json", tc.Refused)
		}
		coveredByVectors[r] = true
	}
	for _, c := range loadCheckedInSettleCases(t) {
		if c.Expect.Ask != nil {
			coveredByVectors[ReasonNone] = true
			continue
		}
		if c.Expect.Refusal != nil {
			coveredByVectors[Reason(c.Expect.Refusal.Reason)] = true
		}
	}

	for r, constName := range declared {
		if coveredByVectors[r] {
			continue
		}
		testName, ok := directReasonTests[r]
		if !ok {
			t.Errorf("declared reason %s (%q) is not covered by any generated vector or directReasonTests", constName, r)
			continue
		}
		if !packageTestExists(t, testName) {
			t.Errorf("directReasonTests[%s] names %q, which does not exist in package tests", constName, testName)
		}
	}
	for r, testName := range directReasonTests {
		if _, ok := declared[r]; !ok {
			t.Errorf("directReasonTests lists undeclared reason %q", r)
		}
		if coveredByVectors[r] {
			t.Errorf("directReasonTests lists %q, which is already covered by generated vectors", r)
		}
		if !packageTestExists(t, testName) {
			t.Errorf("directReasonTests[%q] names %q, which does not exist in package tests", r, testName)
		}
	}
}

const testRawSentinel = "__TR_GO_TEST_RAW_SENTINEL__"

func decodeTestDoc(t *testing.T, raw []byte) map[string]any {
	t.Helper()
	var doc map[string]any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		t.Fatalf("decode test doc: %v", err)
	}
	return doc
}

func navigateParentObject(t *testing.T, root map[string]any, path []any) (map[string]any, string) {
	t.Helper()
	if len(path) == 0 {
		t.Fatal("empty mutation path")
	}
	var cur any = root
	for i := 0; i < len(path)-1; i++ {
		switch step := path[i].(type) {
		case string:
			m, ok := cur.(map[string]any)
			if !ok {
				t.Fatalf("path %v: element %d is not object", path, i)
			}
			next, exists := m[step]
			if !exists {
				t.Fatalf("path %v: missing key %q", path, step)
			}
			cur = next
		case int:
			s, ok := cur.([]any)
			if !ok || step < 0 || step >= len(s) {
				t.Fatalf("path %v: index %d out of range", path, step)
			}
			cur = s[step]
		default:
			t.Fatalf("path %v: unsupported step type %T", path, step)
		}
	}
	parent, ok := cur.(map[string]any)
	if !ok {
		t.Fatalf("path %v: parent is not object", path)
	}
	key, ok := path[len(path)-1].(string)
	if !ok {
		t.Fatalf("path %v: last step must be string", path)
	}
	return parent, key
}

func encodeReplacingSentinel(t *testing.T, doc map[string]any, base, rawValue []byte) []byte {
	t.Helper()
	quoted := []byte(`"` + testRawSentinel + `"`)
	if bytes.Contains(base, quoted) {
		t.Fatal("sentinel unexpectedly present in base bytes")
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(doc); err != nil {
		t.Fatalf("encode mutated doc: %v", err)
	}
	encoded := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	if n := bytes.Count(encoded, quoted); n != 1 {
		t.Fatalf("expected sentinel once, found %d", n)
	}
	out := bytes.Replace(encoded, quoted, rawValue, 1)
	if bytes.Equal(out, base) {
		t.Fatalf("mutation produced unchanged bytes")
	}
	return out
}

func setRawMember(t *testing.T, base, rawValue []byte, path ...any) []byte {
	t.Helper()
	doc := decodeTestDoc(t, base)
	parent, key := navigateParentObject(t, doc, path)
	if _, exists := parent[key]; !exists {
		t.Fatalf("path %v: key %q does not exist", path, key)
	}
	parent[key] = testRawSentinel
	return encodeReplacingSentinel(t, doc, base, rawValue)
}

func addRawMember(t *testing.T, base, rawValue []byte, path ...any) []byte {
	t.Helper()
	doc := decodeTestDoc(t, base)
	parent, key := navigateParentObject(t, doc, path)
	if _, exists := parent[key]; exists {
		t.Fatalf("path %v: key %q already exists", path, key)
	}
	parent[key] = testRawSentinel
	return encodeReplacingSentinel(t, doc, base, rawValue)
}

func dupRawMember(t *testing.T, base []byte, dupKeyRaw, dupValRaw []byte, path ...any) []byte {
	t.Helper()
	doc := decodeTestDoc(t, base)
	parent, key := navigateParentObject(t, doc, path)
	val, exists := parent[key]
	if !exists {
		t.Fatalf("path %v: key %q does not exist", path, key)
	}
	firstBytes, err := json.Marshal(val)
	if err != nil {
		t.Fatalf("marshal existing value: %v", err)
	}
	if dupKeyRaw == nil {
		dupKeyRaw, _ = json.Marshal(key)
	}
	if dupValRaw == nil {
		dupValRaw = firstBytes
	}
	pair := append(append(append(firstBytes, ','), dupKeyRaw...), ':')
	pair = append(pair, dupValRaw...)
	parent[key] = testRawSentinel
	return encodeReplacingSentinel(t, doc, base, pair)
}

func renameOuterKey(t *testing.T, base []byte, key string, rawKeyJSON []byte) []byte {
	t.Helper()
	doc := decodeTestDoc(t, base)
	val, exists := doc[key]
	if !exists {
		t.Fatalf("outer key %q does not exist", key)
	}
	delete(doc, key)
	doc[testRawSentinel] = val
	return encodeReplacingSentinel(t, doc, base, rawKeyJSON)
}

func TestReadJSONForms(t *testing.T) {
	base := vectorNamed(t, "route_chat_completions_plain")
	baseBytes := base.rawBody(t)
	baseRules := base.Rules.toRules()
	baseNow := base.Now
	wantSettle := base.Settle.toSettle()

	var parsedBase map[string]json.RawMessage
	if err := json.Unmarshal(baseBytes, &parsedBase); err != nil {
		t.Fatal(err)
	}
	var ticketStr string
	if err := json.Unmarshal(parsedBase["settlement_ticket"], &ticketStr); err != nil {
		t.Fatal(err)
	}
	escapedTicket := `\u0065` + ticketStr[1:]
	if ticketStr[0] != 'e' {
		t.Fatalf("expected ticket starting with 'e', got %q", ticketStr[:1])
	}

	intForBoolObserved := addRawMember(t, baseBytes, []byte("1"), "observed", "typed")
	intForBoolTerminal := setRawMember(t, baseBytes, []byte("0"), "terminal", "streamed")
	// Confirm each int-for-bool case actually alters its named member.
	obsCheck := decodeTestDoc(t, intForBoolObserved)
	if obsCheck["observed"].(map[string]any)["typed"] != json.Number("1") ||
		obsCheck["terminal"].(map[string]any)["streamed"] != false {
		t.Fatalf("int_for_bool_observed did not land on observed.typed")
	}
	termCheck := decodeTestDoc(t, intForBoolTerminal)
	if termCheck["terminal"].(map[string]any)["streamed"] != json.Number("0") ||
		termCheck["observed"].(map[string]any)["streamed"] != false {
		t.Fatalf("int_for_bool_terminal did not land on terminal.streamed")
	}

	var prettyBuf bytes.Buffer
	if err := json.Indent(&prettyBuf, baseBytes, "", "  "); err != nil {
		t.Fatal(err)
	}
	wsBody := append(append([]byte(" \t\r\n"), prettyBuf.Bytes()...), []byte(" \r\n\t")...)

	tests := []struct {
		name   string
		body   []byte
		reason Reason
	}{
		// Accepted forms matching Python.
		{"compact_valid", baseBytes, ReasonNone},
		{"json_whitespace", wsBody, ReasonNone},
		{"neg_zero_raw_usage", setRawMember(t, baseBytes, []byte("-0"), "raw_usage", "cache_read_tokens"), ReasonNone},
		{"neg_zero_request_fee", setRawMember(t, baseBytes, []byte("-0"), "billing_snapshot", "candidates", 0, "request_fee_micro"), ReasonNone},
		{"escaped_outer_key", renameOuterKey(t, baseBytes, "observed", []byte(`"\u006fbserved"`)), ReasonNone},
		{"escaped_ticket_char", setRawMember(t, baseBytes, []byte(`"`+escapedTicket+`"`), "settlement_ticket"), ReasonNone},

		// Valid JSON accepted by parse, then refused by a later check.
		{"non_ascii_observed_usage_type", addRawMember(t, baseBytes, []byte(`"caf\u00e9"`), "observed", "usage_type"), ReasonExcluded},
		{"non_ascii_utf8_observed_usage_type", addRawMember(t, baseBytes, []byte(`"café"`), "observed", "usage_type"), ReasonExcluded},
		{"valid_surrogate_pair_observed", addRawMember(t, baseBytes, []byte(`"\ud83d\ude00"`), "observed", "usage_type"), ReasonExcluded},
		{"escaped_nul_observed", addRawMember(t, baseBytes, []byte(`"\u0000"`), "observed", "usage_type"), ReasonExcluded},
		{"escaped_backslash_before_ud800", addRawMember(t, baseBytes, []byte(`"\\ud800"`), "observed", "usage_type"), ReasonExcluded},
		{"escaped_nul_ticket", setRawMember(t, baseBytes, []byte(`"\u0000"`), "settlement_ticket"), ReasonTicketForm},
		{"non_ascii_ticket", setRawMember(t, baseBytes, []byte(`"café"`), "settlement_ticket"), ReasonTicketForm},

		// Refused body shapes.
		{"empty_body", []byte(""), ReasonBody},
		{"whitespace_only", []byte(" \t\r\n "), ReasonBody},
		{"root_array", []byte("[]"), ReasonBody},
		{"root_null", []byte("null"), ReasonBody},
		{"root_number", []byte("123"), ReasonBody},
		{"root_string", []byte(`"hello"`), ReasonBody},
		{"root_bool", []byte("true"), ReasonBody},
		{"trailing_object", append(bytes.Clone(baseBytes), []byte(" {}")...), ReasonBody},
		{"trailing_number", append(bytes.Clone(baseBytes), []byte(" 1")...), ReasonBody},
		{"trailing_comma", append(bytes.Clone(baseBytes[:len(baseBytes)-1]), []byte(",}")...), ReasonBody},

		// Encoding and BOM.
		{"utf8_bom", append([]byte{0xef, 0xbb, 0xbf}, baseBytes...), ReasonBody},
		{"utf16_le_bom", append([]byte{0xff, 0xfe}, baseBytes...), ReasonBody},
		{"bomless_utf16_nul", []byte{'{', 0, '}', 0}, ReasonBody},
		{"raw_nul_suffix", append(bytes.Clone(baseBytes), 0), ReasonBody},
		{"raw_nul_in_ticket", setRawMember(t, baseBytes, []byte("\"a\x00b\""), "settlement_ticket"), ReasonBody},
		{"invalid_utf8_ff", append([]byte{0xff}, baseBytes...), ReasonBody},
		{"invalid_utf8_in_ticket", setRawMember(t, baseBytes, []byte("\"a\xffb\""), "settlement_ticket"), ReasonBody},
		{"invalid_utf8_surrogate_bytes", addRawMember(t, baseBytes, []byte("\"\xed\xa0\x80\""), "observed", "usage_type"), ReasonBody},

		// Non-JSON whitespace.
		{"form_feed_ws", append([]byte{0x0c}, baseBytes...), ReasonBody},
		{"vertical_tab_ws", append([]byte{0x0b}, baseBytes...), ReasonBody},
		{"nbsp_ws", append([]byte("\u00a0"), baseBytes...), ReasonBody},
		{"line_sep_ws", append([]byte("\u2028"), baseBytes...), ReasonBody},

		// Duplicate members at every depth.
		{"dup_outer_plain", dupRawMember(t, baseBytes, nil, []byte(`{}`), "observed"), ReasonBody},
		{"dup_outer_escaped", dupRawMember(t, baseBytes, []byte(`"\u006fbserved"`), []byte(`{}`), "observed"), ReasonBody},
		{"dup_snapshot_top", dupRawMember(t, baseBytes, nil, nil, "billing_snapshot", "v"), ReasonBody},
		{"dup_snapshot_rates", dupRawMember(t, baseBytes, nil, nil, "billing_snapshot", "candidates", 0, "rates", "input_micro_per_million"), ReasonBody},
		{"dup_terminal_top", dupRawMember(t, baseBytes, nil, nil, "terminal", "charge_micro"), ReasonBody},
		{"dup_terminal_usage", dupRawMember(t, baseBytes, nil, nil, "terminal", "usage", "uncached_input_tokens"), ReasonBody},
		{"dup_raw_usage", dupRawMember(t, baseBytes, nil, nil, "raw_usage", "input_tokens"), ReasonBody},
		{"dup_observed", dupRawMember(t, baseBytes, nil, nil, "observed", "streamed"), ReasonBody},

		// Numbers: floats, exponents, non-finite, leading zero, plus, bool/string coercions, huge ints.
		{"float_1_0_raw_usage", setRawMember(t, baseBytes, []byte("1000.0"), "raw_usage", "input_tokens"), ReasonBody},
		{"float_1e0_raw_usage", setRawMember(t, baseBytes, []byte("1e0"), "raw_usage", "input_tokens"), ReasonBody},
		{"float_1e3_raw_usage", setRawMember(t, baseBytes, []byte("1e3"), "raw_usage", "input_tokens"), ReasonBody},
		{"float_neg_zero_raw_usage", setRawMember(t, baseBytes, []byte("-0.0"), "raw_usage", "cache_read_tokens"), ReasonBody},
		{"float_1e500_raw_usage", setRawMember(t, baseBytes, []byte("1e500"), "raw_usage", "input_tokens"), ReasonBody},
		{"float_1_0_snapshot_v", setRawMember(t, baseBytes, []byte("1.0"), "billing_snapshot", "v"), ReasonBody},
		{"float_1_0_terminal_charge", setRawMember(t, baseBytes, []byte("1400.0"), "terminal", "charge_micro"), ReasonBody},
		{"nan_raw_usage", setRawMember(t, baseBytes, []byte("NaN"), "raw_usage", "input_tokens"), ReasonBody},
		{"inf_raw_usage", setRawMember(t, baseBytes, []byte("Infinity"), "raw_usage", "input_tokens"), ReasonBody},
		{"neg_inf_raw_usage", setRawMember(t, baseBytes, []byte("-Infinity"), "raw_usage", "input_tokens"), ReasonBody},
		{"plus_sign_int", setRawMember(t, baseBytes, []byte("+1000"), "raw_usage", "input_tokens"), ReasonBody},
		{"leading_zero_int", setRawMember(t, baseBytes, []byte("00"), "raw_usage", "cache_read_tokens"), ReasonBody},
		{"true_for_int_raw_usage", setRawMember(t, baseBytes, []byte("true"), "raw_usage", "input_tokens"), ReasonBody},
		{"true_for_int_snapshot_v", setRawMember(t, baseBytes, []byte("true"), "billing_snapshot", "v"), ReasonBody},
		{"false_for_int_terminal_epoch", setRawMember(t, baseBytes, []byte("false"), "terminal", "epoch"), ReasonBody},
		{"int_for_bool_observed", intForBoolObserved, ReasonBody},
		{"int_for_bool_terminal", intForBoolTerminal, ReasonBody},
		{"string_for_int_raw_usage", setRawMember(t, baseBytes, []byte(`"1000"`), "raw_usage", "input_tokens"), ReasonBody},
		{"negative_int_raw_usage", setRawMember(t, baseBytes, []byte("-1"), "raw_usage", "input_tokens"), ReasonBody},
		{"int64_overflow", setRawMember(t, baseBytes, []byte("9223372036854775808"), "raw_usage", "input_tokens"), ReasonBody},
		{"huge_int_5000_digits", setRawMember(t, baseBytes, []byte(strings.Repeat("9", 5000)), "raw_usage", "input_tokens"), ReasonBody},

		// Lone surrogates and raw control characters.
		{"lone_high_surrogate_ticket", setRawMember(t, baseBytes, []byte(`"\ud800"`), "settlement_ticket"), ReasonBody},
		{"lone_high_surrogate_upper_ticket", setRawMember(t, baseBytes, []byte(`"\uDBFF"`), "settlement_ticket"), ReasonBody},
		{"lone_low_surrogate_ticket", setRawMember(t, baseBytes, []byte(`"\udc00"`), "settlement_ticket"), ReasonBody},
		{"lone_low_surrogate_upper_ticket", setRawMember(t, baseBytes, []byte(`"\uDFFF"`), "settlement_ticket"), ReasonBody},
		{"two_high_surrogates", setRawMember(t, baseBytes, []byte(`"\ud800\ud800"`), "settlement_ticket"), ReasonBody},
		{"high_x_low_surrogate", setRawMember(t, baseBytes, []byte(`"\ud800x\udc00"`), "settlement_ticket"), ReasonBody},
		{"high_escaped_backslash_low", setRawMember(t, baseBytes, []byte(`"\ud800\\udc00"`), "settlement_ticket"), ReasonBody},
		{"reversed_surrogate_pair", setRawMember(t, baseBytes, []byte(`"\udc00\ud800"`), "settlement_ticket"), ReasonBody},
		{"pair_plus_lone_low", setRawMember(t, baseBytes, []byte(`"\ud800\udc00\udfff"`), "settlement_ticket"), ReasonBody},
		{"escaped_backslash_hex_then_lone", setRawMember(t, baseBytes, []byte(`"\u005c\ud800"`), "settlement_ticket"), ReasonBody},
		{"lone_surrogate_outer_key", renameOuterKey(t, baseBytes, "observed", []byte(`"\ud800"`)), ReasonBody},
		{"lone_surrogate_observed_value", addRawMember(t, baseBytes, []byte(`"\ud800"`), "observed", "usage_type"), ReasonBody},
		{"raw_newline_in_string", addRawMember(t, baseBytes, []byte("\"a\nb\""), "observed", "usage_type"), ReasonBody},

		// Excessive nesting depth.
		{"depth_70_snapshot", setRawMember(t, baseBytes, []byte(strings.Repeat("[", 70)+strings.Repeat("]", 70)), "billing_snapshot"), ReasonBody},
		{"depth_70_only_snapshot", []byte(`{"billing_snapshot":` + strings.Repeat("[", 70) + strings.Repeat("]", 70) + `,"settlement_ticket":"a","raw_usage":{},"observed":{},"terminal":{}}`), ReasonBody},
		{"depth_2000_only_snapshot", []byte(`{"billing_snapshot":` + strings.Repeat("[", 2000) + strings.Repeat("]", 2000) + `,"settlement_ticket":"a","raw_usage":{},"observed":{},"terminal":{}}`), ReasonBody},

		// Non-string settlement_ticket values.
		{"ticket_null", setRawMember(t, baseBytes, []byte("null"), "settlement_ticket"), ReasonBody},
		{"ticket_bool", setRawMember(t, baseBytes, []byte("true"), "settlement_ticket"), ReasonBody},
		{"ticket_array", setRawMember(t, baseBytes, []byte("[]"), "settlement_ticket"), ReasonBody},
		{"ticket_object", setRawMember(t, baseBytes, []byte("{}"), "settlement_ticket"), ReasonBody},
	}

	for _, tc := range tests {
		tc := tc
		t.Run(tc.name, func(t *testing.T) {
			got, reason := Read(tc.body, baseRules, baseNow)
			if reason != tc.reason {
				t.Fatalf("reason = %q, want %q", reason, tc.reason)
			}
			if tc.reason == ReasonNone {
				if got == nil || !reflect.DeepEqual(*got, wantSettle) {
					t.Fatalf("accepted settle differed:\ngot:  %+v\nwant: %+v", got, wantSettle)
				}
			} else if got != nil {
				t.Fatalf("expected nil settle on %q, got %+v", reason, got)
			}
		})
	}
}

func TestReadCheckOrderAndKeyHandling(t *testing.T) {
	base := vectorNamed(t, "route_chat_completions_plain")
	baseRules := base.Rules.toRules()
	baseBytes := base.rawBody(t)
	baseNow := base.Now

	// A broken sibling key with a different kid must not interfere with the matching key.
	withBrokenSibling := baseRules
	withBrokenSibling.Keys = []Key{
		{Kid: "broken-unused-kid", PublicKey: "not-valid-base64==", Issuer: "x", Audience: "y"},
		baseRules.Keys[0],
	}
	got, reason := Read(baseBytes, withBrokenSibling, baseNow)
	if reason != ReasonNone || got == nil || !reflect.DeepEqual(*got, base.Settle.toSettle()) {
		t.Fatalf("broken sibling key broke valid settle: got=%+v reason=%q", got, reason)
	}

	// Verify check precedence when two rules are violated at once.
	mutBody := func(fn func(map[string]any)) []byte {
		var m map[string]any
		if err := json.Unmarshal(baseBytes, &m); err != nil {
			t.Fatal(err)
		}
		fn(m)
		raw, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}

	// Body shape beats ticket form.
	if _, r := Read([]byte(`{"settlement_ticket":"bad"}`), baseRules, baseNow); r != ReasonBody {
		t.Fatalf("body before ticket form: got %q", r)
	}
	// Ticket form beats ticket signature, including payload bytes with a backslash
	// before signature verification (detached_jws._json_bytes).
	if _, r := Read(mutBody(func(m map[string]any) { m["settlement_ticket"] = "not.a.valid.jws" }), Rules{}, baseNow); r != ReasonTicketForm {
		t.Fatalf("ticket form before signature: got %q", r)
	}
	var baseMap map[string]any
	if err := json.Unmarshal(baseBytes, &baseMap); err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(baseMap["settlement_ticket"].(string), ".")
	badPayload := base64.RawURLEncoding.EncodeToString([]byte(`{"a":"\u0061"}`))
	if _, r := Read(mutBody(func(m map[string]any) { m["settlement_ticket"] = parts[0] + "." + badPayload + "." + parts[2] }), baseRules, baseNow); r != ReasonTicketForm {
		t.Fatalf("payload backslash before signature: got %q", r)
	}
	// Ticket signature beats expired/epoch/region.
	badSig := vectorNamed(t, "refuse_ticket_bad_signature")
	if _, r := Read(badSig.rawBody(t), Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow+9999); r != ReasonTicketSig {
		t.Fatalf("signature before expiry/epoch/region: got %q", r)
	}
	// Ticket claims (future iat) beat refund and binding.
	if _, r := Read(mutBody(func(m map[string]any) {
		term := m["terminal"].(map[string]any)
		term["terminal_kind"] = "refund"
		term["charge_micro"] = 0
	}), baseRules, baseNow-1000); r != ReasonTicketClaims {
		t.Fatalf("future iat before refund: got %q", r)
	}
	// Audience beats refund and binding.
	wrongAud := vectorNamed(t, "refuse_audience_claim_wrong")
	if _, r := Read(wrongAud.rawBody(t), Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow+9999); r != ReasonAudience {
		t.Fatalf("audience before expiry/epoch/region: got %q", r)
	}
	// Refund beats terminal binding and snapshot hash.
	if _, r := Read(mutBody(func(m map[string]any) {
		term := m["terminal"].(map[string]any)
		term["terminal_kind"] = "refund"
		term["charge_micro"] = 0
		term["workspace_id"] = "ws-other"
	}), baseRules, baseNow); r != ReasonRefund {
		t.Fatalf("refund before binding: got %q", r)
	}
	// Terminal binding beats snapshot hash.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["terminal"].(map[string]any)["workspace_id"] = "ws-other"
		cands := m["billing_snapshot"].(map[string]any)["candidates"].([]any)
		cands[0].(map[string]any)["rates"].(map[string]any)["input_micro_per_million"] = 999
	}), baseRules, baseNow); r != ReasonTicketBinding {
		t.Fatalf("binding before snapshot hash: got %q", r)
	}
	// Snapshot hash beats exclusion.
	if _, r := Read(mutBody(func(m map[string]any) {
		cands := m["billing_snapshot"].(map[string]any)["candidates"].([]any)
		cands[0].(map[string]any)["rates"].(map[string]any)["input_micro_per_million"] = 999
		m["observed"].(map[string]any)["typed"] = false
	}), baseRules, baseNow); r != ReasonSnapshotHash {
		t.Fatalf("snapshot hash before exclusion: got %q", r)
	}
	// Exclusion beats decide off and price.
	decideCase := vectorNamed(t, "route_decide_plain")
	var decMap map[string]any
	if err := json.Unmarshal(decideCase.rawBody(t), &decMap); err != nil {
		t.Fatal(err)
	}
	decMap["observed"].(map[string]any)["app_markup"] = 1
	decBytes, err := json.Marshal(decMap)
	if err != nil {
		t.Fatal(err)
	}
	if _, r := Read(decBytes, Rules{Keys: baseRules.Keys, JournalRegion: baseRules.JournalRegion, Epoch: baseRules.Epoch, Decide: false}, baseNow); r != ReasonExcluded {
		t.Fatalf("exclusion before decide off: got %q", r)
	}
	// Decide off beats price.
	decMap["observed"].(map[string]any)["app_markup"] = 0
	decMap["terminal"].(map[string]any)["charge_micro"] = 999999
	decBytes, err = json.Marshal(decMap)
	if err != nil {
		t.Fatal(err)
	}
	if _, r := Read(decBytes, Rules{Keys: baseRules.Keys, JournalRegion: baseRules.JournalRegion, Epoch: baseRules.Epoch, Decide: false}, baseNow); r != ReasonDecideOff {
		t.Fatalf("decide off before price: got %q", r)
	}
	// Price mismatch beats usage mismatch.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["terminal"].(map[string]any)["charge_micro"] = 999999
		m["raw_usage"].(map[string]any)["reasoning_tokens"] = 10
	}), baseRules, baseNow); r != ReasonPrice {
		t.Fatalf("price before usage: got %q", r)
	}
	// Usage mismatch beats expired ticket.
	if _, r := Read(mutBody(func(m map[string]any) {
		m["raw_usage"].(map[string]any)["reasoning_tokens"] = 10
	}), baseRules, base.Settle.Expires); r != ReasonUsage {
		t.Fatalf("usage before expired: got %q", r)
	}
	// Endpoint length bound (intent) beats expired ticket.
	longEP := vectorNamed(t, "refuse_body_endpoint_over_128")
	if _, r := Read(longEP.rawBody(t), longEP.Rules.toRules(), base.Settle.Expires); r != ReasonBody {
		t.Fatalf("endpoint over 128 before expired: got %q", r)
	}
	// Expired ticket beats epoch and journal region.
	if _, r := Read(baseBytes, Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, base.Settle.Expires); r != ReasonExpired {
		t.Fatalf("expired before epoch: got %q", r)
	}
	// Epoch beats journal region.
	if _, r := Read(baseBytes, Rules{Keys: baseRules.Keys, JournalRegion: "wrong", Epoch: 999}, baseNow); r != ReasonEpoch {
		t.Fatalf("epoch before journal region: got %q", r)
	}
}

func BenchmarkRead(b *testing.B) {
	for _, name := range []string{"route_chat_completions_plain", "multi_candidate_middle", "tier_at_boundary"} {
		tc := vectorNamed(b, name)
		body := tc.rawBody(b)
		rules := tc.Rules.toRules()
		now := tc.Now
		b.Run(name, func(b *testing.B) {
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				got, reason := Read(body, rules, now)
				if reason != ReasonNone || got == nil {
					b.Fatalf("unexpected refusal %q", reason)
				}
			}
		})
	}
}

// The edge hands Python a settlement that owes a lowered tier's price, as
// Python's own async wire does (tests/test_openai_ultrafast.py). Each body is a
// whole one, signed, whose frozen prices hold the route: without the rule the
// edge would take it at them, the Ultrafast price.
func TestReadLeavesALoweredUltrafastTierToPython(t *testing.T) {
	base := vectorNamed(t, "route_chat_completions_plain")
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	rules := base.Rules.toRules()
	rules.Keys = []Key{rules.Keys[0]}
	rules.Keys[0].PublicKey = base64.RawURLEncoding.EncodeToString(public)
	read := func(endpoint string, tier any) (*Settle, Reason) {
		var body struct {
			Snapshot map[string]any `json:"billing_snapshot"`
			Observed map[string]any `json:"observed"`
			Usage    map[string]any `json:"raw_usage"`
			Ticket   string         `json:"settlement_ticket"`
			Terminal map[string]any `json:"terminal"`
		}
		if err := json.Unmarshal(base.rawBody(t), &body); err != nil {
			t.Fatal(err)
		}
		candidate := body.Snapshot["candidates"].([]any)[0].(map[string]any)
		candidate["endpoint_id"] = endpoint
		candidate["model_id"], _, _ = strings.Cut(endpoint, "@")
		body.Terminal["selected_endpoint"] = endpoint
		body.Observed["service_tier"] = tier
		raw, err := json.Marshal(body.Snapshot)
		if err != nil {
			t.Fatal(err)
		}
		snapshot, err := billingv1.ParseSnapshot(raw)
		if err != nil {
			t.Fatal(err)
		}
		hash, err := billingv1.CanonicalHash(snapshot)
		if err != nil {
			t.Fatal(err)
		}
		body.Terminal["snapshot_hash"] = hash
		parts := strings.Split(body.Ticket, ".")
		payload, err := routingsnapshot.DecodeBase64URL(parts[1])
		if err != nil {
			t.Fatal(err)
		}
		var claims ticketClaims
		if err := json.Unmarshal(payload, &claims); err != nil {
			t.Fatal(err)
		}
		claims.SnapshotHash = hash
		signed := parts[0] + "." + base64.RawURLEncoding.EncodeToString(routingsnapshot.CanonicalJSON(claims))
		body.Ticket = signed + "." + base64.RawURLEncoding.EncodeToString(ed25519.Sign(private, []byte(signed)))
		if raw, err = json.Marshal(body); err != nil {
			t.Fatal(err)
		}
		return Read(raw, rules, base.Now)
	}
	for _, model := range []string{"gpt-6-astra", "gpt-6.2-astra"} {
		plain, fast := "openai/"+model+"@openai/prepaid", "openai/"+model+"-ultrafast@openai/prepaid"
		if got, reason := read(fast, "default"); reason != ReasonExcluded || got != nil {
			t.Errorf("%s lowered: %q %+v", fast, reason, got)
		}
		// Its own tier, which the gateway does not name, and the plain model are the edge's.
		for _, taken := range []struct {
			endpoint string
			tier     any
		}{{fast, nil}, {plain, nil}, {plain, "default"}} {
			got, reason := read(taken.endpoint, taken.tier)
			if reason != ReasonNone || got == nil || got.Endpoint != taken.endpoint || got.Charge != base.Settle.Charge {
				t.Errorf("%s at %v: %q %+v", taken.endpoint, taken.tier, reason, got)
			}
		}
	}
}
